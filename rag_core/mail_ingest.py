#!/usr/bin/env python3
"""メールの取り込み・構造化・ノイズ除去・会話の流れ（chatbot の取り込み層）。

■ 何をするか
eml・CSV・Excel のメールから、
  1. 日付・From・To・Cc・件名などのメタ情報を、項目ごとに取り出してまとめる（messages.csv）
  2. ヘッダ・署名・宛名・免責・定型文・区切り線など、要らない行を除く（消さずに removed.csv へ退避する）
  3. 引用を、過去メール 1 通ずつに分ける。手元のメールと重複するものは参照に置き換え、
     手元に無いものは「復元したメール」として残す。インライン返信の直前の引用は、文脈として残す
  4. スレッド（会話の木）を作り、誰から誰へ、どう進んだかを、時刻順の表にする（conversation.csv）
msg は、eml に変換してから入れる（このモジュールは msg を読まない）。

■ 行の分類（8 クラス: body・signature・salutation・boilerplate・quote_header・separator・greeting・password。
  正解の旧ラベル sig・addr・disc・tmpl・qhdr・sep・greet・pw は、読み込み時に LEGACY_LABELS で付け替える）
  特徴量（列名は「群.名前」）: frequency（行が何通・同じ送信者の何通に出るか）・position / signature_zone / part
  （メール・引用ブロック・引用の分割で分かる 1 通の、どこにある行か）・pattern / header（表層の形。実名の一覧は使わない）・
  text / layout / ja / morph（文字種・文体・予約済み品詞列。値は -1）・context（前後 2 行の主な値）・
  stack.ngram（文字 1〜3 gram の TF-IDF ＋ LR の確率。交差検証の予測を重ねる）。
  判定器は HGB（多クラス）。木の数は、内側の交差検証で R@10（本文誤削除を 100 通あたり 10 行に抑えたときの
  再現率）を基準に本数を選ぶ。
  判定（rag_core/noise_decision.py。形式に依存しない）: 同じ交差検証の確率から、消すしきい値（本文誤削除の予算
  10 行／100 通）と、印を付けて残す帯（予算 30 行）を決めてモデルに保存する。連絡先・日時・挨拶・宛先継続・構造ヘッダを校正時に監査する。
  特徴群・分類器・系列モデルの採否は、独立した実データ評価で決める。
  用途（profile）: training（学習データ用）／ evidence（不正検知の証拠用。日時だけの行・お礼や詫びの行を規則では消さない）。
  評価は train 内 OOF と独立 dev に限る。校正には別の calibration を使用する。
  モデルは、フォルダの外に保管した SHA-256 の一覧と照合したバイト列から読み、列名がコードと合わなければ止まる。
  運用: 1 通ごとの失敗の隔離（分類に失敗したメールは何も消さない）、--jobs で特徴量を並列計算、CSV の数式の無害化。

■ 日時
  時差の無い日時（CSV・本文のヘッダ）は、日本時間とみなして比べる（messages.csv の date_utc）。
  日付だけの値は、同じ日の時刻付きの値とは前後を決めない（並べるときは、その日の最後）。

■ 使い方（出力は、すべて UTF-8 BOM 付き CSV。原文を含むので、コミットしない）
  学習:  python rag_core/mail_ingest.py train    --gold-dir <ゴールドデータのフォルダ> --out <モデルのフォルダ>
  評価:  python rag_core/mail_ingest.py evaluate --gold-dir <ゴールドデータのフォルダ> [--group sender|mail] [--seeds 3]
  実行:  python rag_core/mail_ingest.py run --input <eml のフォルダ | .eml | .csv | .xlsx> --out <出力フォルダ>
              --model <モデルのフォルダ> --model-sums <別に保管した SHA256SUMS>
              [--profile evidence|training] [--col text=本文 --col from=差出人 ...]
         ノイズ除去なし（構造化・引用・スレッドだけ）: --model を付けずに --no-noise
  削除には training と独立校正済み --policy が必要。evidence は KEEP または FLAG。
  印を付けた行は本文に残し、removed.csv に action=flag で出す。
学習・評価・ノイズ除去には numpy・scikit-learn・joblib が要る（評価・学習のゴールドの読み込みには pandas・pyarrow も）。
CRF（train の既定。--no-crf で外す）の学習と、CRF を付けたモデルの判定には python-crfsuite が要る。
品詞の列は固定値とする。埋め込みには sentence-transformers、--seq の学習には torch が要る
（--seq のモデルの推論は numpy だけ）。埋め込みモデルは、インターネットに出ずに、ローカルのフォルダから読む。
構造化・引用・スレッドだけなら、標準ライブラリだけで動く（xlsx は chatbot の読み込み器か openpyxl）。
"""

from __future__ import annotations

import argparse
import csv
import functools
import hashlib
import importlib
import importlib.util
import json
import math
import multiprocessing
import os
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Sequence

try:
    from rag_core import noise_adapt as na
    from rag_core import noise_decision as nd
except ImportError:   # rag_core/mail_ingest.py をスクリプトとして実行したとき
    import noise_adapt as na  # type: ignore[no-redef]
    import noise_decision as nd  # type: ignore[no-redef]
# 判定の値（"remove" など）は nd.REMOVE のように名前空間つきで使う（このモジュールの REMOVE は削除対象のラベルの一覧）
DecisionPolicy, decide = nd.DecisionPolicy, nd.decide
recall_at_budget, threshold_for_budget = nd.recall_at_budget, nd.threshold_for_budget

VERSION = "mail-ingest-v4"

LABELS = ("body", "signature", "salutation", "boilerplate", "quote_header", "separator", "greeting", "password")
# 旧ラベルを現行の行分類ラベルへ写像する。tmpl と disc は boilerplate にまとめる。
LEGACY_LABELS = {"sig": "signature", "addr": "salutation", "disc": "boilerplate", "tmpl": "boilerplate",
                 "qhdr": "quote_header", "sep": "separator", "greet": "greeting", "pw": "password"}
REMOVE = LABELS[1:]
LABEL_INDEX = {c: i for i, c in enumerate(LABELS)}


# =============================================================================
# 1. 正規化
# =============================================================================
# 本文は 3 段で持つ:
#   表示用（display_text）  … Excel の制御文字表記・改行コード・見えない文字だけを直す。証拠として見せる本文
#   行の分割用（_line_text） … 表示用 ＋ 特殊空白を半角空白に、倍化した改行を半分に（Outlook 由来のコーパス）
#   照合用（analysis / key） … NFKC・ダッシュ類の統一・数字を 0・空白と引用符の除去。判定と頻度の集計にだけ使う

_XML_ESCAPE = re.compile(r"(?:_x000[Dd]_)(?:\r?\n)?|_x([0-9A-Fa-f]{4})_")
_INVISIBLE = re.compile("[​‌‍⁠﻿­]")
_SPACES = re.compile("[\xa0　\t\v\f]")
_NL_RUN = re.compile(r"\n+")
_DASHES = str.maketrans({ch: "-" for ch in "‐‑‒–—―−"})
RE_QUOTE_MARK = re.compile(r"^\s*(?:[>|＞]+\s*)+")     # 照合用（行頻度のキー・n-gram）
RE_QUOTE_GT = re.compile(r"^\s*(?:[>＞]+\s*)+")        # 引用の深さ・本文の切り出し用


def decode_xml_escapes(text: str) -> str:
    """「_x000D_」などの、Excel が書いた制御文字の表記を戻す（CR・LF は改行、タブは空白、他の制御文字は除く）。"""
    if "_x" not in text:
        return text

    def replace(match: re.Match) -> str:
        code = match.group(1)
        if code is None:
            return "\n"
        value = int(code, 16)
        if value in (0x0A, 0x0D):
            return "\n"
        if value == 0x09:
            return " "
        if value < 0x20:
            return ""
        return match.group(0)

    return _XML_ESCAPE.sub(replace, text)


def display_text(text: str | None) -> str:
    if not text:
        return ""
    text = decode_xml_escapes(str(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _INVISIBLE.sub("", text)


def _halve_newlines(text: str) -> str:
    """改行の連が偶数に偏っている文書（改行が 2 倍化された Outlook 由来）だけ、連を半分にする。"""
    runs = [m.end() - m.start() for m in _NL_RUN.finditer(text)]
    multi = [r for r in runs if r >= 2]
    if len(multi) < 3 or len(multi) < 0.8 * len(runs):
        return text
    if sum(1 for r in multi if r % 2 == 0) < 0.9 * len(multi):
        return text
    return _NL_RUN.sub(lambda m: "\n" * max(1, (m.end() - m.start()) // 2), text)


def _line_text(text: str) -> str:
    text = _SPACES.sub(" ", display_text(text))
    text = _halve_newlines(text)
    return "\n".join(ln.rstrip() for ln in text.split("\n"))


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_DASHES)


def line_key(text: str) -> str:
    """同じ行の照合キー（行頻度の集計に使う）。引用符・空白を落とし、NFKC・小文字・数字を 0 にそろえる。"""
    t = nfkc(RE_QUOTE_MARK.sub("", text)).lower()
    t = re.sub(r"\d", "0", t)
    return re.sub(r"\s+", "", t)


def fold_for_match(text: str) -> str:
    """引用の照合用。NFKC・小文字・数字以外の記号と空白を落とす（改行・引用符・句読点の違いを無視する）。"""
    t = nfkc(text).lower()
    return re.sub(r"[\W_]+", "", t)


# =============================================================================
# 2. 行
# =============================================================================
_SEG_SPLIT = re.compile(r"(?<=[。！？!?])(?![）」』】\s])")


@dataclass(slots=True)
class Line:
    text: str            # 前後の空白を落とした行（引用符を含む）
    idx: int             # 空行を除いた通し番号
    blanks_before: int   # 直前の空行の数
    depth: int           # 引用の深さ（行頭の > | ＞ の個数）
    body: str            # 引用符を剥がした行
    nb: str              # body を NFKC にしたもの（判定用）


def split_lines(text: str) -> list[Line]:
    """本文を非空行のリストにする。空行は blanks_before に畳む。"""
    out: list[Line] = []
    blanks = 0
    for raw in _line_text(text).split("\n"):
        s = raw.strip()
        if not s:
            blanks += 1
            continue
        # 引用の深さは「>」「＞」だけで数える。行頭の「|」は表の罫線のことが多く、引用とみなすと表が引用として抜き出される
        # 照合用のキー line_key では「|」も落とす
        m = RE_QUOTE_GT.match(s)
        depth = sum(m.group(0).count(c) for c in ">＞") if m else 0
        body = RE_QUOTE_GT.sub("", s).strip() if m else s
        out.append(Line(text=s, idx=len(out), blanks_before=blanks, depth=depth, body=body, nb=nfkc(body)))
        blanks = 0
    return out


def split_sentences(line: str) -> list[str]:
    parts = [p for p in (s.strip() for s in _SEG_SPLIT.split(line)) if p]
    return parts or [line]


# =============================================================================
# 3. 正規表現（実名の一覧は使わず、形で取る）
# =============================================================================
RE_DECO = re.compile(r"[*_]+")
RE_ORIG_MSG = re.compile(
    r"^-{2,}\s*(original\s+message|original\s+appointment|forwarded\s+message|元のメッセージ|"
    r"返信元のメッセージ|転送されたメッセージ|転送メッセージ)\s*-{2,}", re.I)
RE_UNDERSCORE_LINE = re.compile(r"^_{8,}$")
RE_WROTE = re.compile(r"(wrote:|さんは書きました[:：]?|が書きました[:：]?|のメッセージ[:：])\s*$", re.I)
RE_QUOTE_STAMP = re.compile(
    r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*(?:[(（][月火水木金土日][)）])?\s*"
    r"\d{1,2}:\d{2}\s*[^@]{0,60}?[\w.+-]+@[\w-]+\.[\w.-]+")
RE_ON_WROTE = re.compile(r"^on\s.{6,200}\swrote:?$", re.I)

# ヘッダ項目。ラベル → 正規化した項目名（長い順に当てる。「送信」が「送信日時」を食わないように）
_FIELD_LABELS = {
    "from": ("from", "sender", "差出人", "送信者", "送信元", "発信者", "発信元"),
    # 「日時」は入れない（会議案内の本文の「日時：…」をヘッダと誤るため）
    "date": ("sent", "date", "送信日時", "送信日", "送信時刻", "送信時間", "送信", "受信日時", "発信日時", "発信日"),
    "to": ("to", "宛先", "宛て先", "受信者"),
    "cc": ("cc",),
    "bcc": ("bcc",),
    "subject": ("subject", "件名", "題名", "表題"),
    "reply_to": ("reply-to",),
    "attach": ("添付ファイル", "attachments", "attachment"),
}
_LABEL_TO_FIELD = {lab: f for f, labs in _FIELD_LABELS.items() for lab in labs}
RE_HDR_FIELD = re.compile(
    r"^\s*(" + "|".join(sorted(map(re.escape, _LABEL_TO_FIELD), key=len, reverse=True)) + r")"
    r"(?:\s*[(（][^)）]{0,12}[)）])?\s*[:：]\s*(.*)$", re.I)
ADDR_FIELDS = {"from", "to", "cc", "bcc", "reply_to"}

RE_ZIP = re.compile(r"〒\s*\d{3}-?\d{4}|\b\d{3}-\d{4}\b")
RE_TEL = re.compile(r"(tel|phone|電話|℡|代表|直通|内線|ext|mobile|携帯|携)\s*[:：.]?\s*[+(]?\d[\d\s()+\-.]{6,}", re.I)
RE_FAX = re.compile(r"(fax|f\s*a\s*x)\s*[:：.]?\s*[+(]?\d", re.I)
RE_PHONE_BARE = re.compile(r"(?<!\d)(0\d{1,4}[-(]\d{1,4}[-)]\d{3,4}|\+\d{2,3}[-\s]\d{1,4}[-\s]\d{3,4}[-\s]\d{3,4})(?!\d)")
RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
RE_URL = re.compile(r"https?://|www\.", re.I)
RE_CORP = re.compile(
    r"株式会社|有限会社|合同会社|\(株\)|㈱|一般社団法人|一般財団法人|公益財団法人|公益社団法人|独立行政法人|"
    r"信用金庫|信用組合|銀行|証券|保険|生命|損保|商事|物産|工業|製作所|ホールディングス|"
    r"co\.,?\s*ltd|corporation|inc\.|k\.k\.|llc", re.I)
RE_DEPT = re.compile(r"(本部|部門|部|課|室|センター|グループ|チーム|支店|営業所|支社|事務局|担当|係|ユニット)$")
RE_TITLE = re.compile(
    r"(会長|社長|副社長|専務|常務|取締役|執行役員|理事長|理事|監事|本部長|部長|次長|課長|室長|支店長|所長|係長|"
    r"主任|主査|調査役|担当者|代表|マネージャ|リーダー|ディレクター|president|manager|director)", re.I)
RE_HONORIFIC = re.compile(r"(様|殿|御中|各位|さん|先生)\s*$")
RE_SAMA_LINE = re.compile(r"^.{0,24}(様|殿|御中|各位)\s*[:：]?\s*$")
RE_GREET_OPEN = re.compile(r"お世話になって|お世話になります|お世話になり|お疲れ様|お疲れさま|ご無沙汰|初めまして|はじめまして|突然のご連絡")
RE_GREET = re.compile(
    r"お世話になって|お世話になります|お疲れ様|お疲れさま|ご無沙汰|よろしくお願い|宜しくお願い|よろしくおねがい|"
    r"お願い申し上げ|ありがとうございま|御礼申し上げ|失礼いたし|失礼します|ご連絡いただき|ご確認のほど|ご査収|"
    r"取り急ぎ|引き続き|以上、|以上です|お手数|恐れ入り|恐縮")
RE_GREET_ONLY = re.compile(
    r"^(以上|以上です|よろしくお願い(いた)?します|宜しくお願い(いた)?します|よろしくお願い申し上げます|"
    r"引き続き(どうぞ)?よろしくお願い(いた)?します|お疲れ様です|お疲れさまです|お世話になっております|"
    r"いつもお世話になっております|大変お世話になっております|ありがとうございます|ありがとうございました|"
    r"承知いたしました|承知しました|了解(いた)?しました)[。!！]?$")
# 名乗り（「株式会社サンプルの山田です。」）。読点・句点をまたがない（「単価の件、了解です。」を名乗りと誤らない）。
# 名前の部分は、空白を 1 つまで含む 1〜8 字で、「件・こと・方・旨・通り・予定」のような名前でない語で終わらない
RE_INTRO = re.compile(r"^[^、。,]{1,30}?の(?![^、。,]*(?:件|こと|事|方|旨|通り|予定|ため|為))"
                      r"[^、。,\s]{1,8}(?:\s[^、。,\s]{1,6})?(です|でございます|と申します)[。!！]?$")
RE_THANKS = re.compile(r"ありがとうございま|御礼申し上げ|お礼申し上げ|申し訳(ござい|あり)ません|失礼いたしました|お詫び")
RE_DISCLAIM = re.compile(
    r"本メール|このメール|当メール|本電子メール|送信専用|自動配信|自動的に送信|配信停止|配信専用|購読|unsubscribe|"
    r"confidential|privileged|機密情報|守秘|無断|転載|複製|破棄|削除してください|心当たり|誤って受信|受信された場合|"
    r"著作権|copyright|all rights reserved|個人情報保護|プライバシーポリシー|お問い合わせ", re.I)
RE_NOTICE = re.compile(r"自動(送信|配信|通知)|送信専用|返信(は)?(できません|不要)|ご返信いただいても|システム(より|から)|通知メール", re.I)
RE_PW = re.compile(r"パスワード|password|passcode|解凍|暗号化|zip|復号", re.I)
_SEP_CHARS = "-=＝─━*＊#・.。‥…~〜_＿+|＋★☆■□◆◇▲▼※▽△○●◎ー"
RE_SEP_RUN = re.compile("([" + re.escape(_SEP_CHARS) + r"])\1{3,}")
RE_SYMBOL_ONLY = re.compile("^[\\s" + re.escape(_SEP_CHARS + "<>＜＞[]()（）") + "]+$")
RE_NAME_LATIN = re.compile(r"^[A-Z][a-z]+,?\s+[A-Z][a-z]+")
# 名前らしい行（一覧を使わず、形で取る）: 漢字だけの 2〜8 字（間に空白 1 つまで）・カタカナの姓名・ローマ字併記
RE_NAME_LIKE = re.compile(r"^[一-龥々]{1,4}\s?[一-龥々]{1,4}$|^[ァ-ヶー]{2,8}\s[ァ-ヶー]{2,8}$")
RE_NAME_PAREN = re.compile(r"[一-龥々]{1,4}\s?[一-龥々]{1,4}\s*[(（][A-Za-z][A-Za-z .,-]{2,40}[)）]")
# 住所らしさ（形で取る）: 都道府県の語尾 → 市区町村の語尾、丁目・番地・階・ハイフン 3 連の番地
RE_ADDRESS = re.compile(r"[都道府県][^\s、。]{1,12}?[市区町村郡]|\d+丁目|番地|\d+-\d+-\d+|\d+(階|F)\b|ビル\s*\d")
RE_DATETIME = re.compile(
    r"\d{4}[/年.-]\d{1,2}[/月.-]\d{1,2}日?|\d{1,2}[/月]\d{1,2}日?|\d{1,2}[:時]\d{2}分?|"
    r"[(（][月火水木金土日][)）]|\d{8}\s*\d{4}")
RE_DT_WORD = re.compile(r"日時|日付|時間|開始|終了|予定|曜日|午前|午後|[~〜\-～/.:年月日時分()（）\s]")
RE_CONTACT_LABEL = re.compile(r"(tel|fax|e-?mail|mail|url|phone|mobile|電話|携帯|直通|代表|内線|住所|所在地|〒)\s*[:：]?", re.I)


def is_sep_line(nb: str) -> bool:
    return bool(RE_SEP_RUN.search(nb)) or (bool(RE_SYMBOL_ONLY.match(nb)) and len(nb) >= 3)


def hdr_field(nb: str) -> tuple[str, str]:
    """ヘッダ項目の行なら (項目名, 値)。違えば ("", "")。"""
    m = RE_HDR_FIELD.match(RE_DECO.sub("", nb))
    if not m:
        return "", ""
    return _LABEL_TO_FIELD[m.group(1).lower()], m.group(2).strip()


def ends_addr_run(nb: str) -> bool:
    """宛先一覧の折り返しが、ここで終わるか（本文・宛名・区切りが始まった）。"""
    return (nb == "" or is_sep_line(nb) or bool(RE_SYMBOL_ONLY.match(nb)) or "。" in nb
            or bool(RE_SAMA_LINE.match(nb)) or nb.endswith(("さん", "さん、")) or nb.startswith("※"))


def contact_kind(nb: str) -> str:
    """連絡先・日時だけの行の種別（email/url/zip/tel/addr の + 連結、datetime、引用の帰属行なら qhdr）。違えば空。"""
    t = nb.strip()
    if not t or "。" in t or len(t) > 300:
        return ""
    if RE_QUOTE_STAMP.match(t) and re.search(r"(?::|wrote:?)$", t):
        return "qhdr"
    kinds = [k for k, r in (("email", RE_EMAIL), ("url", RE_URL), ("zip", RE_ZIP), ("tel", RE_PHONE_BARE))
             if r.search(t)]
    if RE_TEL.search(t) and "tel" not in kinds:
        kinds.append("tel")
    rest = t
    for r in (RE_EMAIL, RE_PHONE_BARE, RE_TEL, RE_FAX, RE_ZIP, RE_CONTACT_LABEL):
        rest = r.sub(" ", rest)
    rest = re.sub(r"https?://\S+|www\.\S+", " ", rest)
    rest = re.sub(r"[\W_]", "", rest)
    if kinds and len(rest) <= 2 and not re.search(r"[A-Za-z]{2}", rest):
        return "+".join(kinds)
    head = RE_CONTACT_LABEL.sub("", RE_ZIP.sub("", t)).lstrip(" :：")
    if len(t) <= 60 and RE_ADDRESS.search(head) and not re.search(r"[ぁ-ん]{2,}|[、を]", head):
        return "+".join([*kinds, "addr"])
    if len(t) <= 80 and "%" not in t and RE_DATETIME.search(t):
        rest = re.sub(r"[\W_\d]", "", RE_DT_WORD.sub("", RE_DATETIME.sub("", t)))
        if len(rest) <= 1:
            return "datetime"
    return ""


def greet_kind(nb: str) -> str:
    """挨拶の定型句だけの行の種別（greet.phrase / greet.intro / greet.thanks）。違えば空。"""
    t = nb.strip()
    if not t:
        return ""
    if RE_GREET_ONLY.match(t):
        return "greet.phrase"
    if len(t) <= 40 and RE_INTRO.match(t) and not re.search(r"\d", t):
        return "greet.intro"
    if len(t) <= 40 and RE_THANKS.search(t) and not re.search(r"\d|件|について|ため", t):
        return "greet.thanks"
    return ""


def subject_line(nb: str) -> bool:
    return hdr_field(nb)[0] == "subject"


# 英字の語は、前後が英字でないときだけ当てる（「ok」が「Tokyo」「Facebook」に当たらないように。\b は日本語の文字も
# 語の文字とみなすので「OKです」に当たらない。そのため英字だけを見る）
RE_CHAT = re.compile(
    r"(はい|いえ|ええ|うん|そう(です|ですね)|わかりました|分かりました|了解|(?<![A-Za-z])ok(?![A-Za-z])|大丈夫|できます|できません|可能|不可|"
    r"いいです|結構です|至急|\?)", re.I)
# 数字・@・:・/ を含む行は、会話文でなく、署名・連絡先・日時の形（「対応可能時間 9:00-18:00」）
RE_NOT_CHAT = re.compile(r"[\d@:/]")


def protected_chat(nb: str) -> bool:
    """短い会話文（相槌・返事）は、頻度が高くても消さない。返信の連鎖では、それが唯一の内容になる。"""
    return (len(nb) < 20 and bool(RE_CHAT.search(nb)) and not RE_GREET_ONLY.match(nb)
            and not RE_NOT_CHAT.search(nb))


# =============================================================================
# 4. 引用の分割（1 通を「新しく書かれた部分」と「引用された過去メール 1 通ずつ」に分ける）
# =============================================================================
@dataclass
class Address:
    name: str = ""
    addr: str = ""

    def label(self) -> str:
        if self.name and self.addr:
            return f"{self.name} <{self.addr}>"
        return self.name or self.addr

    def key(self) -> str:
        return (self.addr or self.name).strip().lower()


@dataclass
class Meta:
    date_iso: str = ""
    date_raw: str = ""
    date_conf: str = ""          # high（構造）/ mid（日時を解析）/ low（日付だけ・推定）/ 空
    sender: Address = field(default_factory=Address)
    to: list[Address] = field(default_factory=list)
    cc: list[Address] = field(default_factory=list)
    bcc: list[Address] = field(default_factory=list)
    subject: str = ""
    message_id: str = ""
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)
    attachments: list[str] = field(default_factory=list)
    origin: str = ""             # eml / columns / body（本文のヘッダから）/ attribution（帰属行から）

    def empty(self) -> bool:
        return not (self.date_raw or self.sender.label() or self.to or self.subject)


@dataclass
class Unit:
    """1 通ぶんの部分。kind = new（新しく書かれた部分）/ quoted（引用された過去メール）。"""
    kind: str
    lines: list[int]                  # 中身の行（ヘッダの行を除く）
    header_lines: list[int] = field(default_factory=list)
    meta: Meta = field(default_factory=Meta)
    context_lines: list[int] = field(default_factory=list)   # new の中の、インライン返信の文脈（引用行）


def _split_address_list(value: str) -> list[str]:
    """「;」「,」で宛先を分ける。引用符と <> の中の区切りは無視する。"""
    parts, buf, quote, angle = [], [], False, 0
    for ch in value.replace("；", ";").replace("，", ","):
        if ch == '"':
            quote = not quote
        elif ch == "<":
            angle += 1
        elif ch == ">":
            angle = max(0, angle - 1)
        if ch in ";," and not quote and angle == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


_RE_MAILTO = re.compile(r"^(.*?)\s*[\[(<]\s*(?:mailto:)?([\w.+-]+@[\w-]+\.[\w.-]+)\s*[\])>]\s*$", re.I)


def parse_addresses(value: str) -> list[Address]:
    out: list[Address] = []
    for part in _split_address_list(display_text(value).replace("\n", " ")):
        m = _RE_MAILTO.match(part)
        if m:
            name, addr = m.group(1), m.group(2)
        else:
            name, addr = parseaddr(part)
            if "@" not in addr:
                bare = RE_EMAIL.search(part)
                name, addr = (part.replace(bare.group(0), ""), bare.group(0)) if bare else (part, "")
        name = name.strip().strip('"').strip("'").strip()
        out.append(Address(name=name, addr=addr.strip().lower()))
    return out


_MONTH_NAMES = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                "november", "december")
_MONTHS = {**{m: i for i, m in enumerate(_MONTH_NAMES, 1)}, **{m[:3]: i for i, m in enumerate(_MONTH_NAMES, 1)},
           "sept": 9}
_RE_YMD = re.compile(r"(\d{4})\s*[年/.-]\s*(\d{1,2})\s*[月/.-]\s*(\d{1,2})\s*日?")
_RE_WAREKI = re.compile(r"(令和|平成)\s*(\d{1,2}|元)\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_RE_EN_MDY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})")     # November 19, 2026 / Jan 2, 2024
_RE_EN_DMY = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})")      # 2 January 2024（イギリス式）
_RE_TIME = re.compile(r"(午前|午後|AM|PM)?\s*(\d{1,2})\s*[:時]\s*(\d{2})?(?:\s*[:分]\s*(\d{2}))?\s*(AM|PM)?", re.I)
_RE_AMPM = re.compile(r"\b(AM|PM)\b|午前|午後", re.I)
_ERA_BASE = {"令和": 2018, "平成": 1988}
_RE_RFC2822 = re.compile(r"^(?:[A-Za-z]{3},\s*)?\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4}\s+\d{1,2}:\d{2}(?::\d{2})?\s*"
                         r"(?:[+-]\d{4}|[A-Z]{1,5})?(?:\s+[A-Z]{1,5})?(?:\s*\(.*\))?$")
# 時差の無い日時（CSV・本文のヘッダ）は、日本時間とみなす（比較用の UTC を作るときだけ。出力の date は元の表記の ISO のまま）
DEFAULT_TZ = timezone(timedelta(hours=9))


_RE_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:Z|[+-]\d{2}:?\d{2})?$")
_RE_TZ_AFTER = re.compile(r"^\s*(Z|[+-]\d{2}:?\d{2}|GMT|UTC|JST)\b", re.I)


def _iso_tz_fix(v: str) -> str:
    """fromisoformat が読める形にする（末尾の Z → +00:00、+0900 → +09:00、時刻と時差の間の空白を詰める）。"""
    v = re.sub(r"\s+(?=[+-]\d{2}:?\d{2}$|Z$)", "", v)
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    return re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)


def _tz_of(token: str) -> timezone:
    t = token.upper()
    if t in ("Z", "GMT", "UTC"):
        return timezone.utc
    if t == "JST":
        return DEFAULT_TZ
    sign = -1 if t[0] == "-" else 1
    digits = t[1:].replace(":", "")
    return timezone(sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4])))


def _rfc2822(v: str) -> str:
    try:
        dt = parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return ""
    return dt.isoformat() if dt is not None else ""


def parse_date(value: str) -> tuple[str, str]:
    """日付の文字列を (ISO 8601, 確度) にする。RFC 2822（eml）・和文・和暦・英文（米式・英式・Gmail の帰属行）に対応。
    読めなければ ("", "")。確度は high（RFC 2822）/ mid（日時を解析）/ low（日付だけ）。"""
    v = nfkc(display_text(value)).strip()
    if not v:
        return "", ""
    # ISO 8601（CSV の書き出しに多い。Z・+0000・+09:00 の時差を捨てずに読む）
    if _RE_ISO.match(v):
        try:
            dt = datetime.fromisoformat(_iso_tz_fix(v.replace(" ", "T", 1)))
            return dt.isoformat(), "high" if dt.tzinfo else "mid"
        except ValueError:
            pass
    # RFC 2822 の形のときは、標準の解析を使う。標準の解析は寛容で、「… 10:30 PM」の午後を落として読むので、
    # 午前・午後の表記があるときは使わない
    if _RE_RFC2822.match(v) and not _RE_AMPM.search(v) and (iso := _rfc2822(v)):
        return iso, "high"
    y = mo = d = None
    rest = v
    m = _RE_WAREKI.search(v)
    if m:
        n = 1 if m.group(2) == "元" else int(m.group(2))
        y, mo, d = _ERA_BASE[m.group(1)] + n, int(m.group(3)), int(m.group(4))
        rest = v[m.end():]
    elif m := _RE_YMD.search(v):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        rest = v[m.end():]
    elif (m := _RE_EN_MDY.search(v)) and m.group(1).lower() in _MONTHS:
        y, mo, d = int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))
        rest = v[m.end():]
    elif (m := _RE_EN_DMY.search(v)) and m.group(2).lower() in _MONTHS:
        y, mo, d = int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1))
        rest = v[m.end():]
    if y is None:
        # 形が少し崩れた RFC 2822（末尾にタイムゾーンの名前が 2 つ等）。午前・午後の表記があれば使わない
        if not _RE_AMPM.search(v) and (iso := _rfc2822(v)):
            return iso, "mid"
        return "", ""
    try:
        datetime(y, mo, d)
    except ValueError:
        return "", ""
    t = _RE_TIME.search(rest)
    if not t:
        return f"{y:04d}-{mo:02d}-{d:02d}", "low"
    hour, minute, sec = int(t.group(2)), int(t.group(3) or 0), int(t.group(4) or 0)
    ampm = (t.group(1) or t.group(5) or "").upper()
    if ampm in ("午後", "PM") and hour < 12:
        hour += 12
    if ampm in ("午前", "AM") and hour == 12:
        hour = 0
    # 時刻の後ろの時差（Z・+0000・+09:00・GMT・UTC・JST）。あれば付ける（無ければ時差なし＝比較では日本時間とみなす）
    tz = None
    if tzm := _RE_TZ_AFTER.match(rest[t.end():]):
        tz = _tz_of(tzm.group(1))
    try:
        return datetime(y, mo, d, hour, minute, sec, tzinfo=tz).isoformat(), "mid"
    except ValueError:
        return f"{y:04d}-{mo:02d}-{d:02d}", "low"


def date_utc(iso: str) -> datetime | None:
    """比較用の UTC の時刻。時差の無い値は日本時間（DEFAULT_TZ）とみなす。日付だけの値は、その日の 0 時（日本時間）。"""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=DEFAULT_TZ)
    return dt.astimezone(timezone.utc)


def time_key(meta: Meta) -> tuple:
    """並べ替えの鍵。日時の分からないものは最後。日付だけの値は、その日の最後に置く（同じ日の時刻付きより後）。"""
    dt = date_utc(meta.date_iso)
    if dt is None:
        return (1, 0.0)
    return (0, dt.timestamp() + (86399 if len(meta.date_iso) == 10 else 0))


def is_before(a: Meta, b: Meta) -> bool | None:
    """a が b より前か。分からなければ None（日時が無い・日付だけの値が同じ日の値と比べられる）。"""
    ta, tb = date_utc(a.date_iso), date_utc(b.date_iso)
    if ta is None or tb is None:
        return None
    if (len(a.date_iso) == 10 or len(b.date_iso) == 10) and \
            ta.astimezone(DEFAULT_TZ).date() == tb.astimezone(DEFAULT_TZ).date():
        return None
    return ta < tb


def _apply_field(meta: Meta, fname: str, value: str) -> None:
    if fname == "from":
        addrs = parse_addresses(value)
        if addrs:
            meta.sender = addrs[0]
    elif fname in ("to", "cc", "bcc"):
        getattr(meta, fname).extend(parse_addresses(value))
    elif fname == "date":
        meta.date_raw = value
        meta.date_iso, meta.date_conf = parse_date(value)
    elif fname == "subject":
        meta.subject = value
    elif fname == "attach":
        meta.attachments.extend(p.strip() for p in re.split(r"[;,；、]", value) if p.strip())


@dataclass
class _HeaderBlock:
    end: int
    meta: Meta
    fields: set[str]


def parse_header_block(lines: Sequence[Line], i: int, *, min_fields: int) -> _HeaderBlock | None:
    """行 i から始まるヘッダの塊（From:/差出人: など）を読む。項目が足りなければ None。"""
    meta = Meta(origin="body")
    fields: set[str] = set()
    last = ""
    j = i
    while j < len(lines):
        ln = lines[j]
        fname, value = hdr_field(ln.nb)
        if fname:
            if j > i and ln.blanks_before > 0:
                break
            _apply_field(meta, fname, value)
            fields.add(fname)
            last = fname
            j += 1
            continue
        # 折り返した宛先一覧（To/Cc の後、空行を挟まずに続く行）
        if last in ADDR_FIELDS and ln.blanks_before == 0 and not ends_addr_run(ln.nb) and j > i:
            _apply_field(meta, last, ln.nb)
            j += 1
            continue
        break
    if j == i:
        return None
    core_ok = "from" in fields or ("date" in fields and "subject" in fields)
    if len(fields) < min_fields or (min_fields >= 2 and not core_ok):
        return None
    return _HeaderBlock(end=j, meta=meta, fields=fields)


def is_attribution(nb: str) -> bool:
    t = nb.strip()
    return bool(RE_ON_WROTE.match(t) or RE_WROTE.search(t)
                or (RE_QUOTE_STAMP.match(t) and re.search(r"[:：]$", t)))


def attribution_meta(nb: str) -> Meta:
    meta = Meta(origin="attribution")
    meta.date_raw = nb
    meta.date_iso, meta.date_conf = parse_date(nb)
    em = RE_EMAIL.search(nb)
    name = ""
    t = re.sub(r"\s*(wrote:?|さんは書きました[:：]?|が書きました[:：]?|のメッセージ[:：])\s*$", "", nb, flags=re.I)
    t = re.sub(r"^on\s+", "", t, flags=re.I)
    t = RE_EMAIL.sub("", t)
    t = re.sub(r"[<>\[\]()（）]", " ", t)
    t = re.sub(r"\bat\b", " ", t)
    tm = [x for x in _RE_TIME.finditer(t) if x.group(3) or x.group(1) or x.group(5)]
    if tm:
        name = t[tm[-1].end():]
    else:
        # 時刻の無い帰属行（「山田太郎さんは書きました:」）: 日付を除いた残り全体を名前とみなす
        name = re.sub(r"\d{4}\s*[年/.-]\s*\d{1,2}\s*[月/.-]\s*\d{1,2}\s*日?", " ", t)
    name = name.strip(" ,、:：")
    meta.sender = Address(name=name[:60], addr=em.group(0).lower() if em else "")
    return meta


def segment_mail(lines: Sequence[Line], *, own_header_at_top: bool) -> tuple[list[Unit], Meta | None]:
    """1 通を部分に分ける。戻り値は (部分の一覧, 本文の先頭にあった自分自身のヘッダ)。

    own_header_at_top: CSV・Excel のように、本文の先頭に自分自身のヘッダ（From:/件名: …）が貼られている入力。
    eml では、本文の先頭のヘッダは転送された過去メールなので、False にする。
    """
    n = len(lines)
    # (先頭行, 中身の先頭行, ヘッダ行, メタ, 引用の最小の深さ)。最小の深さがあるとき、それより浅い深さ 0 の行
    # （引用の下に書いた返事）は、引用に入れず、新しく書かれた部分に戻す。
    #   ・「> -----Original Message-----」「> From:」のように、引用記号の付いた区切り → その行の深さ
    #   ・帰属行（「…wrote:」）の直後が、より深い引用 → 帰属行の深さ + 1
    #   ・引用記号の無い区切り（Outlook の転送・返信）→ なし（次の区切りまで、全部が引用）
    starts: list[tuple[int, int, list[int], Meta, int | None]] = []
    own_meta: Meta | None = None
    own_header: list[int] = []

    def boundary_before(i: int) -> bool:
        """行 i の直前が、区切り（本文の先頭・空行・「>」だけの空の引用行・区切り線・引用の深さの変化）か。"""
        return (i == 0 or lines[i].blanks_before > 0 or not lines[i - 1].nb or is_sep_line(lines[i - 1].nb)
                or lines[i - 1].depth != lines[i].depth)

    i = 0
    while i < n:
        nb = RE_DECO.sub("", lines[i].nb).strip()
        min_depth = lines[i].depth or None
        if RE_ORIG_MSG.match(nb) or (RE_UNDERSCORE_LINE.match(nb) and i + 1 < n
                                     and parse_header_block(lines, i + 1, min_fields=1)):
            hb = parse_header_block(lines, i + 1, min_fields=1)
            if hb:
                starts.append((i, hb.end, list(range(i, hb.end)), hb.meta, min_depth))
                i = hb.end
            else:
                starts.append((i, i + 1, [i], Meta(origin="body"), min_depth))
                i += 1
            continue
        hb = parse_header_block(lines, i, min_fields=2)
        if hb:
            at_top = all(is_sep_line(lines[k].nb) for k in range(i))
            if own_header_at_top and at_top and not starts and own_meta is None:
                own_meta, own_header = hb.meta, list(range(0, hb.end))
                i = hb.end
                continue
            # 本文の途中のヘッダの塊は、差出人の項目があり、直前が区切りのときだけ認める
            # （会議案内の「件名：…」「場所：…」のような本文を、引用と誤らないため）
            if "from" in hb.fields and (at_top or boundary_before(i)):
                starts.append((i, hb.end, list(range(i, hb.end)), hb.meta, min_depth))
                i = hb.end
                continue
        deeper = i + 1 < n and lines[i + 1].depth > lines[i].depth
        if is_attribution(nb) and (lines[i].depth > 0 or i + 1 >= n or deeper
                                   or RE_QUOTE_STAMP.match(nb) or RE_ON_WROTE.match(nb)):
            starts.append((i, i + 1, [i], attribution_meta(nb), lines[i].depth + 1 if deeper else None))
            i += 1
            continue
        i += 1

    units: list[Unit] = []
    first = starts[0][0] if starts else n
    new_lines = [k for k in range(len(own_header), first)]
    # 新しく書かれた部分の中の「>」の引用: 後ろに本文が続くならインライン返信の文脈、末尾に固まるなら引用の 1 通
    quoted_tail: list[int] = []
    last_plain = max((k for k in new_lines if lines[k].depth == 0), default=-1)
    body_lines, context = [], []
    for k in new_lines:
        if lines[k].depth > 0 and not lines[k].nb:
            continue                    # 「>」だけの空の引用行は、どの部分にも入れない（中身の無い引用の 1 通を作らない）
        if lines[k].depth == 0:
            body_lines.append(k)
        elif k < last_plain:
            context.append(k)
        else:
            quoted_tail.append(k)
    new_unit = Unit(kind="new", lines=body_lines, header_lines=own_header, meta=own_meta or Meta(),
                    context_lines=context)
    units.append(new_unit)
    if quoted_tail:
        units.append(Unit(kind="quoted", lines=quoted_tail, meta=Meta(origin="body")))
    # 引用の 1 通ごとの「最小の深さ」（無ければ 0 = 次の区切りまで全部）。浅い行を、外側の 1 通に戻すのに使う
    unit_depth: list[int] = [0] + ([min(lines[k].depth for k in quoted_tail)] if quoted_tail else [])
    for s, (start, body_start, hdr, meta, min_depth) in enumerate(starts):
        end = starts[s + 1][0] if s + 1 < len(starts) else n
        rng = list(range(body_start, end))
        unit = Unit(kind="quoted", lines=[], header_lines=hdr, meta=meta)
        implicit: Unit | None = None    # 区切りの無い外側のメール（差出人不明）
        implicit_depth = 0
        if min_depth is not None:
            for k in rng:
                d = lines[k].depth
                if d >= min_depth:
                    unit.lines.append(k)
                elif d == 0:
                    # 引用の下に書いた返事は、新しく書かれた部分に戻す（引用の 1 通が重複と判定されても、消えない）
                    new_unit.lines.append(k)
                elif lines[k].nb:
                    # 深い引用の後に続く、浅い引用の行（外側のメールの続き・署名）は、その深さを含む外側の 1 通に戻す。
                    # 外側の 1 通が無ければ（外側のメールに区切りが無い）、差出人不明の外側の 1 通を作って入れる
                    outer = next((u for u, ud in zip(reversed(units), reversed(unit_depth))
                                  if u.kind == "quoted" and ud <= d), None)
                    if outer is None:
                        if implicit is None:
                            implicit, implicit_depth = Unit(kind="quoted", lines=[], meta=Meta(origin="body")), d
                        outer = implicit
                        implicit_depth = min(implicit_depth, d)
                    outer.lines.append(k)
        else:
            unit.lines = rng
        if implicit is not None:        # 外側（新しい方）を、内側の 1 通より前に置く（引用の連なりは新しい順）
            units.append(implicit)
            unit_depth.append(implicit_depth)
        units.append(unit)
        unit_depth.append(min_depth or 0)
    for u in units:
        u.lines.sort()
    return units, own_meta


def unit_position(units: Sequence[Unit], n: int) -> dict[str, list[float]]:
    """構造の特徴量（plus）: 各行が何通目の部分か・その部分の末尾からの距離・ヘッダの行か・帰属行か・文脈の行か。"""
    msg_index = [0.0] * n
    from_end = [0.0] * n
    rel = [0.0] * n
    in_hdr = [0.0] * n
    ctx = [0.0] * n
    for u_i, u in enumerate(units):
        content = sorted(u.lines)
        for r, k in enumerate(content):
            msg_index[k] = float(u_i)
            from_end[k] = float(len(content) - 1 - r)
            rel[k] = r / max(len(content) - 1, 1)
        for k in u.header_lines:
            msg_index[k] = float(u_i)
            in_hdr[k] = 1.0
            from_end[k] = float(len(content))
        for k in u.context_lines:
            ctx[k] = 1.0
    return {"part.index": msg_index, "part.lines_to_end": from_end, "part.relative": rel, "part.in_header": in_hdr, "part.is_inline_context": ctx}


# =============================================================================
# 5. 行の特徴量（列名は「群.名前」）
# =============================================================================
def _char_ratios(s: str) -> dict[str, float]:
    n = len(s) or 1
    kanji = kana = ascii_ = digit = sym = space = 0
    for ch in s:
        o = ord(ch)
        if ch.isspace():
            space += 1
        elif ch.isdigit():
            digit += 1
        elif ch.isascii():
            if ch.isalpha():
                ascii_ += 1
            else:
                sym += 1
        elif 0x4E00 <= o <= 0x9FFF:
            kanji += 1
        elif 0x3040 <= o <= 0x30FF:
            kana += 1
        else:
            sym += 1
    return {"text.kanji_ratio": kanji / n, "text.kana_ratio": kana / n, "text.latin_ratio": ascii_ / n,
            "text.digit_ratio": digit / n, "text.symbol_ratio": sym / n, "text.space_ratio": space / n}


def _starts_new_mail(lines: Sequence[Line], i: int) -> bool:
    """マーカー無しで貼られた過去メールの先頭（宛名行の直後に、書き出しの挨拶）。"""
    if i == 0 or not RE_SAMA_LINE.match(lines[i].nb):
        return False
    for j in range(i + 1, min(i + 4, len(lines))):
        nb = lines[j].nb
        if not nb or is_sep_line(nb) or RE_SAMA_LINE.match(nb):
            continue
        return bool(RE_GREET_OPEN.search(nb))
    return False


def find_blocks(lines: Sequence[Line]) -> list[int]:
    """各行の引用ブロック番号（ヘッダの塊の先頭・引用の深さの変化・マーカー無しの過去メールの先頭で切る）。"""
    blk = [0] * len(lines)
    cur, prev_depth, prev_hdr = 0, 0, False
    for i, ln in enumerate(lines):
        nb = RE_DECO.sub("", ln.nb)
        is_orig = bool(RE_ORIG_MSG.match(nb)) or bool(RE_QUOTE_STAMP.match(nb))
        is_hdr = bool(hdr_field(ln.nb)[0])
        if is_orig or (is_hdr and not prev_hdr) or ln.depth != prev_depth or _starts_new_mail(lines, i):
            cur += 1
        blk[i] = cur
        prev_depth, prev_hdr = ln.depth, is_hdr or is_orig
    return blk


def sig_zone(lines: Sequence[Line], blocks: Sequence[int]) -> tuple[list[int], list[int]]:
    """ブロックの末尾から遡る「署名らしい領域」。連絡先の手掛かりが 1 つも無ければ領域にしない。"""
    n = len(lines)
    in_zone, depth = [0] * n, [-1] * n
    per_blk: dict[int, list[int]] = defaultdict(list)
    for i, b in enumerate(blocks):
        per_blk[b].append(i)
    for idx in per_blk.values():
        end = next((i for i in reversed(idx) if lines[i].nb and not is_sep_line(lines[i].nb)), None)
        if end is None:
            continue
        zone: list[int] = []
        anchor, misses = False, 0
        for i in reversed([j for j in idx if j <= end]):
            nb = lines[i].nb
            if is_sep_line(nb):
                zone.append(i)
                continue
            contact = bool(RE_TEL.search(nb) or RE_FAX.search(nb) or RE_ZIP.search(nb) or RE_EMAIL.search(nb))
            org = bool(RE_CORP.search(nb) or RE_DEPT.search(nb) or RE_TITLE.search(nb) or RE_URL.search(nb))
            if contact or org or (len(nb) <= 30 and "。" not in nb):
                zone.append(i)
                anchor = anchor or contact
                misses = 0
                continue
            misses += 1
            if misses > 1:
                break
            zone.append(i)
        if not anchor:
            continue
        zone.sort()
        while zone and is_sep_line(lines[zone[0]].nb):
            zone.pop(0)
        for k, i in enumerate(zone):
            in_zone[i], depth[i] = 1, k
    return in_zone, depth


def _zone_spans(flag: Sequence[int]) -> list[tuple[int, int, int]]:
    n = len(flag)
    out = [(0, -1, -1)] * n
    i = 0
    while i < n:
        if not flag[i]:
            i += 1
            continue
        j = i
        while j < n and flag[j]:
            j += 1
        for k in range(i, j):
            out[k] = (j - i, k - i, j - 1 - k)
        i = j
    return out


_SHAPE_RULES = ((re.compile(r"[一-龥々〆ヵヶ]+"), "K"), (re.compile(r"[ァ-ヶー]+"), "T"),
                (re.compile(r"[a-z]+"), "a"), (re.compile(r"0+"), "0"))
PAIR_SEP = "\x1f"
TAIL_LINES = 8          # 「メールの末尾」とみなす行数（corpus.tail_share）


def shape_key(key: str) -> str:
    """行の型（line_key の漢字・カタカナ・英字・数字の連続を 1 文字に畳む）。名前や番号が違う同じ型の行
    （署名の氏名・電話の行、通知の定型の行）を同じものとして数える。"""
    for rx, ch in _SHAPE_RULES:
        key = rx.sub(ch, key)
    return key


def doc_keys(text: str) -> tuple[set[str], set[str], set[str], set[str]]:
    """1 通の (行のキー, 行の型, 連続する 2 行の組, 末尾の行のキー) の集合。"""
    keys = [line_key(ln.text) for ln in split_lines(text)]
    pairs = {a + PAIR_SEP + b for a, b in zip(keys, keys[1:])}
    return set(keys), {shape_key(k) for k in keys}, pairs, set(keys[-TAIL_LINES:])


@dataclass
class LineStats:
    """入力のメール群から数える頻度（ラベル不要。実行時の入力から毎回作るので、対象のメール群に合う）。
    doc_df: 行が何通に出るか / sender_df: 同じ送信者の何通に出るか / shape_df: 行の型が何通に出るか /
    pair_df: 連続する 2 行の組が何通に出るか（署名・免責のような、塊で繰り返す行） / tail_df: 行が末尾に出る通数。"""
    n_docs: int = 0
    doc_df: dict[str, int] = field(default_factory=dict)
    sender_df: dict[str, dict[str, int]] = field(default_factory=dict)
    sender_n: dict[str, int] = field(default_factory=dict)
    shape_df: dict[str, int] = field(default_factory=dict)
    pair_df: dict[str, int] = field(default_factory=dict)
    tail_df: dict[str, int] = field(default_factory=dict)

    @classmethod
    def build(cls, docs: Iterable[tuple[str, str]]) -> LineStats:
        doc_df: Counter[str] = Counter()
        shape_df: Counter[str] = Counter()
        pair_df: Counter[str] = Counter()
        tail_df: Counter[str] = Counter()
        sender_df: dict[str, Counter[str]] = defaultdict(Counter)
        sender_n: Counter[str] = Counter()
        n = 0
        for text, sender in docs:
            n += 1
            keys, shapes, pairs, tails = doc_keys(text)
            doc_df.update(keys)
            shape_df.update(shapes)
            pair_df.update(pairs)
            tail_df.update(tails)
            sender_n[sender] += 1
            if sender:
                sender_df[sender].update(keys)
        return cls(n_docs=n, doc_df=dict(doc_df), sender_df={s: dict(c) for s, c in sender_df.items()},
                   sender_n=dict(sender_n), shape_df=dict(shape_df), pair_df=dict(pair_df), tail_df=dict(tail_df))


class _CountsPlusSelf:
    """行頻度の表に、1 通ぶん（そのメール自身の行）を足したように見せる（表は複写しない）。"""

    def __init__(self, base: Any, keys: set[str]) -> None:
        self.base, self.keys = base, keys

    def get(self, key: str, default: int = 0) -> int:
        v = (self.base.get(key, 0) if self.base else 0) + (1 if key in self.keys else 0)
        return v if v else default


class _SenderPlusSelf:
    def __init__(self, base: dict, sender: str, keys: set[str]) -> None:
        self.base, self.sender, self.keys = base, sender, keys

    def get(self, sender: str, default: Any = None) -> Any:
        if sender == self.sender:
            return _CountsPlusSelf(self.base.get(sender, {}), self.keys)
        return self.base.get(sender, default)


def stats_with_doc(stats: LineStats, text: str, sender: str) -> LineStats:
    """学習側の行頻度に、評価する 1 通を足したもの（評価の unseen 用）。run は入力全体の統計（自分を含む）を使うので、条件をそろえる。"""
    keys, shapes, pairs, tails = doc_keys(text)
    sender_n = dict(stats.sender_n)
    sender_n[sender] = sender_n.get(sender, 0) + 1
    return LineStats(n_docs=stats.n_docs + 1, doc_df=_CountsPlusSelf(stats.doc_df, keys),  # type: ignore[arg-type]
                     sender_df=_SenderPlusSelf(stats.sender_df, sender, keys) if sender else stats.sender_df,  # type: ignore[arg-type]
                     sender_n=sender_n, shape_df=_CountsPlusSelf(stats.shape_df, shapes),  # type: ignore[arg-type]
                     pair_df=_CountsPlusSelf(stats.pair_df, pairs),  # type: ignore[arg-type]
                     tail_df=_CountsPlusSelf(stats.tail_df, tails))  # type: ignore[arg-type]


_CTX_KEYS = ("layout.is_separator", "pattern.phone", "pattern.postal_code", "pattern.email", "pattern.company", "pattern.department", "pattern.job_title", "frequency.sender_rate", "frequency.mail_rate",
             "text.has_period", "text.chars", "pattern.disclaimer", "header.field", "text.short_no_period")
_CTX_KEYS_PLUS = ("pattern.name_like", "pattern.street_address", "part.in_header", "pattern.greeting")
_CTX_KEYS_JA = ("ja.ends_polite", "ja.hiragana_ratio", "ja.script_switch_rate", "morph.proper_noun_ratio")
# 特徴量の構成を定義する。CLI の既定は ja。
# v4: ja に、メール群全体の繰り返しの構造（行の型・連続する行の組・末尾に出る割合）と、段落の集計を足したもの
FEATURE_SETS = ("base", "plus", "ja", "v4")
CORPUS_NAMES = ("corpus.shape_rate", "corpus.shape_variety", "corpus.pair_prev_rate", "corpus.pair_next_rate",
                "corpus.tail_share", "paragraph.lines", "paragraph.index_from_end", "paragraph.line_index",
                "paragraph.contact_ratio", "paragraph.mean_mail_rate", "paragraph.max_pair_rate")


def corpus_values(lines: Sequence[Line], stats: LineStats):
    """v4 の列（CORPUS_NAMES の順）。段落は空行で区切る。"""

    import numpy as np

    n = len(lines)
    out = np.zeros((n, len(CORPUS_NAMES)), dtype=np.float32)
    if n == 0:
        return out
    nd = max(stats.n_docs, 1)
    keys = [line_key(ln.text) for ln in lines]
    df = [stats.doc_df.get(k, 0) for k in keys]
    pair = [stats.pair_df.get(a + PAIR_SEP + b, 0) / nd for a, b in zip(keys, keys[1:])]
    prev = [0.0] + pair
    nxt = pair + [0.0]
    contact = [bool(RE_TEL.search(ln.nb) or RE_EMAIL.search(ln.nb) or RE_ZIP.search(ln.nb) or RE_URL.search(ln.nb))
               for ln in lines]
    para = []
    cur = -1
    for i, ln in enumerate(lines):
        if i == 0 or ln.blanks_before > 0:
            cur += 1
        para.append(cur)
    members: dict[int, list[int]] = defaultdict(list)
    for i, pid in enumerate(para):
        members[pid].append(i)
    for i, k in enumerate(keys):
        sd = stats.shape_df.get(shape_key(k), 0)
        idx = members[para[i]]
        out[i] = (sd / nd, math.log1p(sd) - math.log1p(df[i]), prev[i], nxt[i],
                  stats.tail_df.get(k, 0) / max(df[i], 1), len(idx), cur - para[i], idx.index(i),
                  sum(contact[j] for j in idx) / len(idx), sum(df[j] for j in idx) / len(idx) / nd,
                  max(max(prev[j], nxt[j]) for j in idx))
    return out
CONTEXT_OFFSETS = {-2: "prev2", -1: "prev1", 1: "next1", 2: "next2"}


# ---- 日本語の特徴量（feature_set=ja） ------------------------------------------------
# 文末の丁寧語（本文らしさ）・普通体の文末・助詞（名詞の羅列＝署名・宛名・住所と、文＝本文を分ける）
_RE_POLITE_END = re.compile(r"(です|ます|ました|ません|でした|ましょう|でしょう(か)?|ください|下さい|いたします|致します|"
                            r"願います|ございます|存じます|申し上げます|まして|ますが|ですが|ません(が|でした))"
                            r"[。．.！!？?」』）)\s～〜ー]*$")
_RE_POLITE = re.compile(r"です|ます|ました|ません|ください|下さい|いたし|致し|願い|ござい|存じ|申し上げ")
_RE_PLAIN_END = re.compile(r"(だ|である|した|する|ない|よ|ね|か|な|た)[。．.！!？?」』）)\s]*$")
_RE_PARTICLE = re.compile(r"(?<=[一-龥々ァ-ヶーA-Za-z0-9])(は|が|を|に|で|と|へ|も|から|まで|より)(?=[一-龥々ァ-ヶーぁ-んA-Za-z0-9])")
_RE_BULLET = re.compile(r"^\s*([・■□●○◆◇▼▲※★☆\-*]|\d{1,2}[.)．）]|[①-⑳]|[(（]\d{1,2}[)）])")
_RE_BRACKET_TAG = re.compile(r"^\s*[【\[［〔].{1,20}[】\]］〕]")


def _script_of(ch: str) -> int:
    o = ord(ch)
    if ch.isspace():
        return 0
    if 0x4E00 <= o <= 0x9FFF or ch in "々〆ヵヶ":
        return 1
    if 0x3040 <= o <= 0x309F:
        return 2
    if 0x30A0 <= o <= 0x30FF or 0xFF66 <= o <= 0xFF9F:
        return 3
    if ch.isdigit():
        return 5
    if ch.isalpha():
        return 4
    return 6


_JA_NAMES = ("ja.hiragana_ratio", "ja.katakana_ratio", "ja.longest_kanji_run", "ja.longest_katakana_run", "ja.script_switch_rate", "ja.ends_polite", "ja.has_polite",
             "ja.ends_plain", "ja.particle_ratio", "ja.fullwidth_ascii_ratio", "ja.ends_with_noun", "layout.starts_bullet", "layout.bracket_tag")
_POS_NAMES = ("morph.tokens", "morph.noun_ratio", "morph.proper_noun_ratio", "morph.person_name_ratio", "morph.place_name_ratio", "morph.particle_ratio", "morph.aux_verb_ratio", "morph.verb_ratio",
              "morph.symbol_ratio", "morph.ends_with_predicate")

# Reserved morphology columns retain the same missing-value encoding in training and inference.
def _pos_values(body: str) -> tuple[float, ...]:
    return (-1.0,) * len(_POS_NAMES)


def _ja_values(body: str) -> tuple[float, ...]:
    s = body.strip()
    n = len(s) or 1
    scripts = [_script_of(ch) for ch in s]
    hira = scripts.count(2)
    kata = scripts.count(3)
    runs = {1: 0, 3: 0}
    cur, run = -1, 0
    switches = 0
    prev = -1
    for sc in scripts:
        run = run + 1 if sc == cur else 1
        cur = sc
        if sc in runs and run > runs[sc]:
            runs[sc] = run
        if sc not in (0, 6):
            if prev != -1 and sc != prev:
                switches += 1
            prev = sc
    core = re.sub(r"[\s。．.！!？?」』）)～〜ー、,]+$", "", s)
    last = _script_of(core[-1]) if core else 0
    width = sum(1 for ch in s if ord(ch) >= 0xFF01 and unicodedata.normalize("NFKC", ch) != ch)
    return (hira / n, kata / n, float(min(runs[1], 30)), float(min(runs[3], 30)), switches / n,
            float(bool(_RE_POLITE_END.search(s))), float(bool(_RE_POLITE.search(s))),
            float(bool(_RE_PLAIN_END.search(s))), len(_RE_PARTICLE.findall(s)) / n, width / n,
            float(last in (1, 3, 4, 5)), float(bool(_RE_BULLET.match(s))), float(bool(_RE_BRACKET_TAG.match(s))))


# ---- 行の文字列だけで決まる特徴量（キャッシュする） ----------------------------------------
_STATIC_BASE = ("text.kanji_ratio", "text.kana_ratio", "text.latin_ratio", "text.digit_ratio", "text.symbol_ratio", "text.space_ratio", "text.chars", "text.words", "layout.is_separator",
                "layout.separator_run", "text.has_period", "text.has_comma", "text.ends_with_period", "text.long_no_period", "pattern.postal_code", "pattern.phone", "pattern.fax",
                "pattern.phone_digits", "pattern.email", "pattern.url", "pattern.company", "pattern.department", "pattern.job_title", "pattern.honorific",
                "pattern.addressee_line", "pattern.greeting", "pattern.greeting_only", "pattern.disclaimer", "header.original_message", "header.field",
                "header.quote_stamp", "header.wrote", "pattern.latin_name", "text.short_no_period", "_addr_field", "_looks_cont",
                "_ends_addr_run")
_STATIC_PLUS = ("pattern.name_like", "pattern.name_in_paren", "pattern.street_address", "pattern.auto_notice", "pattern.password", "pattern.self_intro", "header.attribution",
                "pattern.contact_only", "pattern.greeting_rule", "text.sentences")
_PRIVATE = {"_addr_field", "_looks_cont", "_ends_addr_run"}     # 計算の途中でだけ使う（特徴量には入れない）
# 特徴量の除外列（候補構成）。妥当性は独立評価で確認する。
_REDUNDANT = {"pattern.greeting_only", "pattern.greeting_rule", "morph.particle_ratio", "text.kana_ratio", "text.words",
              "morph.tokens"}


def _static_names(level: int) -> tuple[str, ...]:
    return _STATIC_BASE + (_STATIC_PLUS if level >= 1 else ()) + (_JA_NAMES + _POS_NAMES if level >= 2 else ())


@functools.lru_cache(maxsize=400_000)
def _static_values(nb: str, body: str, level: int) -> tuple[float, ...]:
    """行の文字列だけで決まる値（正規表現・文字の割合・日本語の特徴量）。署名・免責・挨拶は、メールが違っても
    同じ行が何度も出るので、文字列ごとにキャッシュして、再計算を避ける。"""
    cr = _char_ratios(body)
    sep_run = RE_SEP_RUN.search(nb)
    nbd = RE_DECO.sub("", nb)
    fname = hdr_field(nb)[0]
    vals = [cr["text.kanji_ratio"], cr["text.kana_ratio"], cr["text.latin_ratio"], cr["text.digit_ratio"], cr["text.symbol_ratio"], cr["text.space_ratio"],
            float(len(body)), float(len(body.split())), float(is_sep_line(nb)),
            float(len(sep_run.group(0)) if sep_run else 0), float("。" in nb), float("、" in nb),
            float(nb.endswith(("。", "！", "？", ".", "!", "?"))), float("。" not in nb and len(body) >= 8),
            float(bool(RE_ZIP.search(nb))), float(bool(RE_TEL.search(nb))), float(bool(RE_FAX.search(nb))),
            float(bool(RE_PHONE_BARE.search(nb))), float(bool(RE_EMAIL.search(nb))), float(bool(RE_URL.search(nb))),
            float(bool(RE_CORP.search(nb))), float(bool(RE_DEPT.search(nb))), float(bool(RE_TITLE.search(nb))),
            float(bool(RE_HONORIFIC.search(nb))), float(bool(RE_SAMA_LINE.match(nb))),
            float(bool(RE_GREET.search(nb))), float(bool(RE_GREET_ONLY.match(nb))),
            float(bool(RE_DISCLAIM.search(nb))), float(bool(RE_ORIG_MSG.match(nbd))), float(bool(fname)),
            float(bool(RE_QUOTE_STAMP.match(nbd))), float(bool(RE_WROTE.search(nb))),
            float(bool(RE_NAME_LATIN.match(nb))), float(len(body) <= 30 and "。" not in nb),
            float(fname in ADDR_FIELDS),
            float("。" not in nb and bool(RE_EMAIL.search(nb) or nb.rstrip().endswith((";", ",", "、", ">")))),
            float(ends_addr_run(nb))]
    if level >= 1:
        vals += [float(bool(RE_NAME_LIKE.match(nb))), float(bool(RE_NAME_PAREN.search(nb))),
                 float(bool(RE_ADDRESS.search(nb))), float(bool(RE_NOTICE.search(nb))), float(bool(RE_PW.search(nb))),
                 float(bool(RE_INTRO.match(nb))), float(is_attribution(nbd)), float(bool(contact_kind(nb))),
                 float(bool(greet_kind(nb))), float(len(split_sentences(nb)))]
    if level >= 2:
        vals += list(_ja_values(body)) + list(_pos_values(body))
    return tuple(vals)


@dataclass
class Feats:
    """1 通の行ごとの特徴量（行 × 列の float32 の配列）。辞書を行ごとに持つと、評価でメモリが足りなくなるため。"""
    names: tuple[str, ...]
    x: Any

    def __len__(self) -> int:
        return len(self.x)

    @functools.cached_property
    def pos(self) -> dict[str, int]:
        return {c: j for j, c in enumerate(self.names)}

    def col(self, name: str, default: float = 0.0):
        import numpy as np

        j = self.pos.get(name)
        return self.x[:, j] if j is not None else np.full(len(self.x), default, dtype=np.float32)


def line_features(lines: Sequence[Line], stats: LineStats, sender: str, *, feature_set: str = "plus",
                  units: Sequence[Unit] | None = None) -> Feats:
    """1 通の行ごとの特徴量。feature_set: base（行頻度・位置・表層のパターン・文字種）/ plus（引用の分割の位置と、
    名前・住所らしさを追加）/ ja（plus に、日本語の文体と予約済み品詞列を追加）/
    v4（ja に、メール群の繰り返しの構造と段落の集計を追加）。"""
    import numpy as np

    level = FEATURE_SETS.index(feature_set)
    s_names = _static_names(level)
    keep_static = [j for j, c in enumerate(s_names) if c not in _PRIVATE and c not in _REDUNDANT]
    j_addr, j_cont, j_end = s_names.index("_addr_field"), s_names.index("_looks_cont"), s_names.index("_ends_addr_run")
    j_hdr, j_orig, j_stamp = s_names.index("header.field"), s_names.index("header.original_message"), s_names.index("header.quote_stamp")
    j_sep = s_names.index("layout.is_separator")
    n = len(lines)
    dyn_names = ("position.line_index", "position.lines_to_end", "position.relative", "position.block_lines_to_end", "position.block_content_to_end", "signature_zone.inside",
                 "signature_zone.index", "signature_zone.lines", "signature_zone.lines_to_end", "signature_zone.relative", "position.block_lines", "position.block_relative",
                 "layout.blank_lines_before", "layout.quote_depth", "position.mail_lines", "frequency.mails", "frequency.mail_rate", "frequency.sender_mails", "frequency.sender_count", "frequency.sender_rate",
                 "frequency.sender_known", "position.lines_since_separator", "header.continued", "header.address_continued")
    u_names = ("part.index", "part.lines_to_end", "part.relative", "part.in_header", "part.is_inline_context") if level >= 1 else ()
    ctx_keys = _CTX_KEYS + (_CTX_KEYS_PLUS if level >= 1 else ()) + (_CTX_KEYS_JA if level >= 2 else ())
    names = (tuple(s_names[j] for j in keep_static) + dyn_names + u_names
             + tuple(f"context.{CONTEXT_OFFSETS[off]}.{k}" for off in (-2, -1, 1, 2) for k in ctx_keys)
             + (CORPUS_NAMES if level >= 3 else ()))
    if n == 0:
        return Feats(names, np.zeros((0, len(names)), dtype=np.float32))
    blocks = find_blocks(lines)
    blk_size: Counter[int] = Counter(blocks)
    blk_last = {b: i for i, b in enumerate(blocks)}
    blk_content_last: dict[int, int] = {}
    for i, ln in enumerate(lines):
        if ln.nb and not is_sep_line(ln.nb):
            blk_content_last[blocks[i]] = i
    zone_flag, zone_depth = sig_zone(lines, blocks)
    zone_span = _zone_spans(zone_flag)
    upos = unit_position(units, n) if level >= 1 and units is not None else None
    s_df = stats.sender_df.get(sender, {}) if sender else {}
    s_n = stats.sender_n.get(sender, 0) if sender else 0

    n_static = len(keep_static)
    x = np.empty((n, len(names)), dtype=np.float32)
    dist_sep = 99
    prev_blk = -1
    in_hdr = in_addr_run = False
    for i, ln in enumerate(lines):
        b = blocks[i]
        if b != prev_blk:
            dist_sep, prev_blk = 99, b
        sv = _static_values(ln.nb, ln.body, level)
        key = line_key(ln.text)
        sep = bool(sv[j_sep])
        is_hdr_line = bool(sv[j_hdr] or sv[j_orig] or sv[j_stamp])
        hdr_cont = float(in_hdr and bool(sv[j_cont]) and not is_hdr_line)
        in_hdr = is_hdr_line or bool(hdr_cont)
        if is_hdr_line:
            in_addr_run = bool(sv[j_addr])
            hdr_addr_cont = 0.0
        elif in_addr_run and ln.blanks_before == 0 and not sv[j_end]:
            hdr_addr_cont = 1.0
        else:
            in_addr_run = False
            hdr_addr_cont = 0.0
        zl, zp, ze = zone_span[i]
        df = stats.doc_df.get(key, 0)
        sdf = s_df.get(key, 0)
        row = x[i]
        row[:n_static] = [sv[j] for j in keep_static]
        row[n_static:n_static + len(dyn_names)] = (
            i, n - 1 - i, i / max(n - 1, 1), blk_last[b] - i, blk_content_last.get(b, blk_last[b]) - i,
            zone_flag[i], zone_depth[i], zl, ze, zp / max(zl - 1, 1) if zl else -1.0, blk_size[b],
            (i - (blk_last[b] - blk_size[b] + 1)) / max(blk_size[b] - 1, 1), min(ln.blanks_before, 3), ln.depth, n,
            df, df / max(stats.n_docs, 1), s_n, sdf, sdf / s_n if s_n >= 3 else 0.0, 1.0 if s_n >= 3 else 0.0,
            min(dist_sep, 20), hdr_cont, hdr_addr_cont)
        if u_names:
            row[n_static + len(dyn_names):n_static + len(dyn_names) + len(u_names)] = (
                [upos[k][i] for k in u_names] if upos is not None else -1.0)
        dist_sep = 0 if sep else dist_sep + 1

    # 前後 2 行の値（端は -1）
    pos = {c: j for j, c in enumerate(names)}
    src = x[:, [pos[k] for k in ctx_keys]]
    base_col = n_static + len(dyn_names) + len(u_names)
    width = len(ctx_keys)
    for o_i, off in enumerate((-2, -1, 1, 2)):
        block = np.full((n, width), -1.0, dtype=np.float32)
        if off < 0 and n > -off:
            block[-off:] = src[:off]
        elif off > 0 and n > off:
            block[:-off] = src[off:]
        x[:, base_col + o_i * width:base_col + (o_i + 1) * width] = block
    if level >= 3:
        x[:, len(names) - len(CORPUS_NAMES):] = corpus_values(lines, stats)
    return Feats(names, x)


# =============================================================================
# 6. モデル（文字 n-gram の LR を HGB に重ねる。行の並びの平滑化）
# =============================================================================
NG_COLS = ([f"stack.ngram.{c}" for c in LABELS] + [f"stack.ngram_prev.{c}" for c in LABELS]
           + [f"stack.ngram_next.{c}" for c in LABELS])
EMB_COLS = ([f"stack.embedding.{c}" for c in LABELS] + [f"stack.embedding_prev.{c}" for c in LABELS]
            + [f"stack.embedding_next.{c}" for c in LABELS])
MAIL_COLS = [f"stack.mail_share.{c}" for c in LABELS]
STACK_COLS = {"ng": NG_COLS, "emb": EMB_COLS, "mail": MAIL_COLS}
HGB_PARAMS = {"learning_rate": 0.06, "max_leaf_nodes": 15, "min_samples_leaf": 8,
              "l2_regularization": 1.0}
HGB_ROUNDS = 400
HGB_MAX_ROUNDS = 400
HGB_ROUND_STEP = 50
BODY_FP_BUDGET = 10.0          # 本文誤削除の予算（100 通あたりの行数）。木の数としきい値をこれで決める
FLAG_BUDGET = 30.0             # 印を付けて残す帯の広さ（この予算で消すことになる行に印を付ける）


def _ngram_norm(text: str) -> str:
    return re.sub(r"\d", "0", nfkc(RE_QUOTE_MARK.sub("", text)).strip())


class NgramLR:
    """行の文字 1〜3 gram の TF-IDF ＋ ロジスティック回帰。挨拶・名乗り・定型文の言い回しの変種に効く。"""

    def __init__(self) -> None:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.linear_model import LogisticRegression

        self.vec = TfidfVectorizer(analyzer="char", ngram_range=(1, 3), min_df=3, sublinear_tf=True,
                                   max_features=200_000)
        self.lr = LogisticRegression(C=4.0, max_iter=2000)

    def fit(self, texts: Sequence[str], labels: Sequence[str]) -> NgramLR:
        self.lr.fit(self.vec.fit_transform([_ngram_norm(t) for t in texts]), list(labels))
        return self

    def predict(self, texts: Sequence[str]):
        import numpy as np

        out = np.zeros((len(texts), len(LABELS)))
        if len(texts) == 0:
            return out
        p = self.lr.predict_proba(self.vec.transform([_ngram_norm(t) for t in texts]))
        for j, c in enumerate(self.lr.classes_):
            out[:, LABEL_INDEX[c]] = p[:, j]
        return out


# ---- 埋め込み（学習しない小さな日本語の埋め込みモデル）＋ 小さな MLP -------------------------------
EMB_PREFIX = "トピック: "        # ruri-v3 の分類・クラスタリング用の接頭辞（モデルカードの 1+3 方式）
EMB_MAX_CHARS = 200              # 長い行は先頭だけ（行の種類の判定には十分。速度のため）


def model_dir_digest(folder: Path) -> str:
    """埋め込みモデルのフォルダの識別値（ファイルの相対パスと中身の SHA-256 から作る。.cache は除く）。"""
    h = hashlib.sha256()
    files = sorted(p for p in folder.rglob("*") if p.is_file() and ".cache" not in p.relative_to(folder).parts)
    if not files:
        raise SystemExit(f"[中止] 埋め込みモデルのフォルダが空です: {folder}")
    for p in files:
        h.update(p.relative_to(folder).as_posix().encode("utf-8") + b"\0" + _sha256(p).encode("ascii") + b"\n")
    return h.hexdigest()


def _emb_norm(text: str) -> str:
    return re.sub(r"\s+", " ", _ngram_norm(text))[:EMB_MAX_CHARS]


class LineEmbedder:
    """行の埋め込み。同じ行（正規化後）は 1 回だけ計算する。cache_path を渡すと、ファイルにも保存する
    （キーは SHA-1。行の文字列は保存しない。ただし、ベクトルから元の行を推測される可能性はゼロではないので、
    実データのキャッシュはコミットしない）。モデルは、ローカルのフォルダからだけ読む（ネットワークに出ない）。"""

    def __init__(self, model_dir: Path, *, prefix: str = EMB_PREFIX, batch_size: int = 64,
                 cache_path: Path | None = None, digest: str | None = None) -> None:
        self.model_dir = Path(model_dir).resolve()
        if not (self.model_dir / "config.json").is_file():
            raise SystemExit(f"[中止] 埋め込みモデルのフォルダではありません（config.json が無い）: {self.model_dir}")
        self.digest = digest or model_dir_digest(self.model_dir)
        self.prefix = prefix
        self.batch_size = batch_size
        self.cache_path = cache_path
        self.mem: dict[str, Any] = {}
        self._model: Any = None
        self._dirty = False
        if cache_path and cache_path.is_file():
            self._load_cache(cache_path)

    def _cache_id(self) -> str:
        return hashlib.sha256(f"sha256-v2\0{self.digest}\0{self.prefix}\0{EMB_MAX_CHARS}".encode()).hexdigest()

    def _load_cache(self, path: Path) -> None:
        import numpy as np

        try:
            with np.load(path, allow_pickle=False) as z:
                if str(z["cache_id"]) != self._cache_id():
                    print(f"[注意] 埋め込みのキャッシュは、別のモデル・設定のものなので使いません: {path}")
                    return
                for k, v in zip(z["keys"], z["vecs"]):
                    self.mem[str(k)] = v
        except Exception as e:  # 壊れたキャッシュは使わない（計算し直す）
            print(f"[注意] 埋め込みのキャッシュを読めないので、使いません: {path}（{type(e).__name__}）")

    def save_cache(self) -> None:
        import numpy as np

        if not self.cache_path or not self._dirty or not self.mem:
            return
        keys = list(self.mem)
        tmp = self.cache_path.with_name(self.cache_path.name + ".tmp.npz")
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(tmp, cache_id=np.array(self._cache_id()), keys=np.array(keys),
                 vecs=np.stack([self.mem[k] for k in keys]))
        os.replace(tmp, self.cache_path)      # 書き込みの途中で落ちても、前のキャッシュが残る
        self._dirty = False

    def model(self) -> Any:
        if self._model is None:
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(str(self.model_dir), device="cpu", local_files_only=True)
        return self._model

    def encode(self, texts: Sequence[str]):
        import numpy as np

        keys = []
        todo: dict[str, str] = {}
        for t in texts:
            norm = _emb_norm(t)
            k = hashlib.sha256(norm.encode("utf-8")).hexdigest()
            keys.append(k)
            if k not in self.mem:
                todo[k] = norm
        if todo:
            items = sorted(todo.items(), key=lambda kv: len(kv[1]))    # 長さをそろえて、詰め物の計算を減らす
            vecs = self.model().encode([self.prefix + v for _, v in items], batch_size=self.batch_size,
                                       normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False)
            for (k, _), v in zip(items, vecs):
                self.mem[k] = v.astype(np.float32)
            self._dirty = True
        if not keys:
            return np.zeros((0, 0), dtype=np.float32)
        return np.stack([self.mem[k] for k in keys])


class EmbedMLP:
    """埋め込みの上の小さな MLP（隠れ層 1 つ。非線形）。埋め込みモデル自体は学習しない（少ないデータで過学習させない）。"""

    def __init__(self, embedder: LineEmbedder, seed: int = 0) -> None:
        self.embedder = embedder
        self.seed = seed
        self.clf: Any = None

    def fit(self, texts: Sequence[str], labels: Sequence[str]) -> EmbedMLP:
        from sklearn.neural_network import MLPClassifier

        x = self.embedder.encode(texts)
        counts = Counter(labels)
        # 検証の取り分けは層化されるので、1 件しかないクラスがあると取り分けられない → そのときは打ち切りなし
        early = min(counts.values()) >= 5 and len(labels) >= 200
        self.clf = MLPClassifier(hidden_layer_sizes=(128,), alpha=1e-3, learning_rate_init=1e-3, batch_size=256,
                                 max_iter=200 if early else 60, early_stopping=early, validation_fraction=0.1,
                                 n_iter_no_change=8, random_state=self.seed)
        self.clf.fit(x, list(labels))
        return self

    def predict(self, texts: Sequence[str]):
        import numpy as np

        out = np.zeros((len(texts), len(LABELS)))
        if len(texts) == 0:
            return out
        p = self.clf.predict_proba(self.embedder.encode(texts))
        for j, c in enumerate(self.clf.classes_):
            out[:, LABEL_INDEX[c]] = p[:, j]
        return out


# ---- メールの構成比（1 通の中の各ラベルの行の割合）。メルマガ・自動通知・人のメールの度合いを、行に重ねる ----------


def mail_vector(x, ng):
    """1 通の集計: 行の特徴量 (n, d) の平均と最大、n-gram の確率 (n, 3×ラベル数) の自分の列の平均と最大、行数の対数。"""
    import numpy as np

    n = len(x)
    if n == 0:
        return np.zeros(2 * x.shape[1] + 2 * len(LABELS) + 1, dtype=np.float64)
    q = ng[:, :len(LABELS)]
    return np.concatenate([x.mean(0), x.max(0), q.mean(0), q.max(0), [np.log1p(n)]]).astype(np.float64)


class MailShare:
    """メールの集計から、そのメールの行のラベルの構成比を予測する（標準化 ＋ リッジ回帰。重みは npz で保存）。"""

    def __init__(self, alpha: float = 30.0) -> None:
        self.alpha = alpha
        self.w: dict[str, Any] = {}

    def fit(self, vecs, shares) -> MailShare:
        import numpy as np
        from sklearn.linear_model import Ridge

        mu, sd = vecs.mean(0), vecs.std(0)
        sd[sd < 1e-9] = 1.0
        r = Ridge(alpha=self.alpha).fit((vecs - mu) / sd, shares)
        self.w = {"mu": mu, "sd": sd, "coef": np.asarray(r.coef_), "intercept": np.asarray(r.intercept_)}
        return self

    def predict(self, vecs):
        import numpy as np

        w = self.w
        p = np.clip(((vecs - w["mu"]) / w["sd"]) @ w["coef"].T + w["intercept"], 0.0, 1.0)
        s = p.sum(1, keepdims=True)
        return p / np.where(s > 0, s, 1.0)

    def lines(self, x, ng):
        """1 通の各行に、そのメールの構成比を並べる。"""
        import numpy as np

        return np.repeat(self.predict(mail_vector(x, ng)[None, :]), len(x), axis=0)


# ---- 行の並びの線形連鎖 CRF（HGB の確率の上。周辺確率を HGB の確率と平均する） ----------------------
CRF_STRUCT = ("part.in_header", "layout.is_separator", "signature_zone.inside", "layout.quote_depth",
              "position.lines_to_end")


class LineCRF:
    """python-crfsuite（MIT）。モデルはバイト列で持ち、メモリから開く（pickle を使わない）。"""

    def __init__(self, c1: float = 0.05, c2: float = 0.01, max_iterations: int = 150) -> None:
        self.params = {"c1": c1, "c2": c2, "max_iterations": max_iterations}
        self.blob: bytes = b""
        self._tagger: Any = None

    @staticmethod
    def items(p, feats: Feats) -> list[dict[str, float]]:
        n = len(p)
        cols = {c: feats.col(c, 0.0)[:n] for c in CRF_STRUCT}
        out = []
        for i in range(n):
            f = {"bias": 1.0, "s:in_header": float(cols["part.in_header"][i]),
                 "s:separator": float(cols["layout.is_separator"][i]),
                 "s:signature_zone": float(cols["signature_zone.inside"][i]),
                 f"s:quote_depth:{min(int(max(cols['layout.quote_depth'][i], 0)), 3)}": 1.0,
                 f"s:to_end:{_end_bucket(cols['position.lines_to_end'][i])}": 1.0}
            if i == 0:
                f["first"] = 1.0
            if i == n - 1:
                f["last"] = 1.0
            for j, c in enumerate(LABELS):
                v = float(p[i, j])
                f[f"p:{c}"] = v
                f[f"b:{c}:{min(int(v * 5), 4)}"] = 1.0
                if i > 0:
                    f[f"prev:{c}"] = float(p[i - 1, j])
                if i + 1 < n:
                    f[f"next:{c}"] = float(p[i + 1, j])
            out.append(f)
        return out

    def fit(self, seqs: Sequence[tuple[Any, Feats, Sequence[str]]], work_dir: Path) -> LineCRF:
        """seqs: (HGB の交差検証の確率 (n, 8), 特徴量, 正解ラベル)。学習は一時ファイル経由（work_dir の中）。"""
        import pycrfsuite

        tr = pycrfsuite.Trainer(verbose=False)
        for p, feats, y in seqs:
            if len(p):
                tr.append(pycrfsuite.ItemSequence(self.items(p, feats)), list(y))
        tr.set_params({**self.params, "feature.possible_transitions": True})
        work_dir.mkdir(parents=True, exist_ok=True)
        path = work_dir / f".crf_{os.getpid()}_{id(self)}.crfsuite"
        try:
            tr.train(str(path))
            self.blob = path.read_bytes()
        finally:
            path.unlink(missing_ok=True)
        self._tagger = None
        return self

    @classmethod
    def from_bytes(cls, blob: bytes, params: dict | None = None) -> LineCRF:
        crf = cls(**(params or {}))
        crf.blob = blob
        return crf

    def predict(self, p, feats: Feats):
        """各行・各ラベルの周辺確率 (n, 8)。"""
        import numpy as np
        import pycrfsuite

        out = np.zeros((len(p), len(LABELS)))
        if len(p) == 0:
            return out
        if self._tagger is None:
            self._tagger = pycrfsuite.Tagger()
            self._tagger.open_inmemory(self.blob)
        tg = self._tagger
        tg.set(pycrfsuite.ItemSequence(self.items(p, feats)))
        known = set(tg.labels())
        for j, c in enumerate(LABELS):
            if c in known:
                out[:, j] = [tg.marginal(c, i) for i in range(len(p))]
        return out


def _end_bucket(v: float) -> str:
    v = int(v)
    return "0" if v <= 0 else "1" if v == 1 else "2" if v == 2 else "3-5" if v <= 5 else "6-10" if v <= 10 else "11+"


def ngram_context(p):
    """1 通ぶんの n-gram の確率 (n, ラベル数) に、前後の行の確率を足して (n, 3×ラベル数) にする（端は -1）。"""
    import numpy as np

    n = len(p)
    prev = np.full_like(p, -1.0)
    nxt = np.full_like(p, -1.0)
    if n > 1:
        prev[1:] = p[:-1]
        nxt[:-1] = p[1:]
    return np.hstack([p, prev, nxt])


def fit_transitions(label_seqs: Iterable[Sequence[str]]):
    """ラベルの並びから、遷移確率 (9, 9) と、先頭の確率 (9,) を推定する（加算 1 の平滑化）。"""
    import numpy as np

    k = len(LABELS)
    trans = np.ones((k, k))
    start = np.ones(k)
    for seq in label_seqs:
        ids = [LABEL_INDEX[c] for c in seq]
        if not ids:
            continue
        start[ids[0]] += 1
        for a, b in zip(ids, ids[1:]):
            trans[a, b] += 1
    return trans / trans.sum(axis=1, keepdims=True), start / start.sum()


def smooth_proba(proba, trans, start, weight: float):
    """前向き後向きアルゴリズムで、行の並びを考慮した確率にする。weight で元の確率と混ぜる（0 なら何もしない）。"""
    import numpy as np

    if weight <= 0 or len(proba) == 0:
        return proba
    e = np.clip(proba, 1e-6, 1.0)
    n, k = e.shape
    alpha = np.zeros((n, k))
    beta = np.ones((n, k))
    alpha[0] = start * e[0]
    alpha[0] /= alpha[0].sum()
    for t in range(1, n):
        alpha[t] = (alpha[t - 1] @ trans) * e[t]
        alpha[t] /= alpha[t].sum()
    for t in range(n - 2, -1, -1):
        beta[t] = trans @ (e[t + 1] * beta[t + 1])
        beta[t] /= beta[t].sum()
    post = alpha * beta
    post /= post.sum(axis=1, keepdims=True)
    return (1 - weight) * proba + weight * post


# ---- 行の並びのモデル（BiGRU。HGB の確率への残差） ---------------------------------------
SEQ_FEATS = ("layout.quote_depth", "layout.blank_lines_before", "signature_zone.inside", "part.in_header", "part.is_inline_context", "header.field", "layout.is_separator", "text.chars",
             "position.relative", "text.has_period", "pattern.greeting", "pattern.contact_only", "ja.ends_polite", "frequency.mail_rate", "frequency.sender_rate")
SEQ_HIDDEN = 32
_LOGP_FLOOR = 1e-6


def seq_inputs(p, feats: Feats):
    """BiGRU の入力: HGB の確率 (n, 8) ＋ 構造の値（尺度をそろえる。無い列は 0）。"""
    import numpy as np

    cols = []
    for c in SEQ_FEATS:
        v = feats.col(c, 0.0).astype(np.float32)
        if c == "layout.quote_depth":
            v = np.minimum(v, 5) / 5
        elif c == "layout.blank_lines_before":
            v = v / 3
        elif c == "text.chars":
            v = np.log1p(np.maximum(v, 0)) / 6
        cols.append(v)
    return np.hstack([np.asarray(p, dtype=np.float32), np.stack(cols, axis=1)]) if len(p) else \
        np.zeros((0, len(LABELS) + len(SEQ_FEATS)), dtype=np.float32)


def _sigmoid(v):
    import numpy as np

    return 1.0 / (1.0 + np.exp(-v))


def _gru_np(x, w_ih, w_hh, b_ih, b_hh, reverse: bool):
    """torch.nn.GRU の 1 方向ぶんの計算（ゲートの並びは r, z, n。torch と同じ式）。"""
    import numpy as np

    n = len(x)
    hid = w_hh.shape[1]
    gi = x @ w_ih.T + b_ih
    out = np.zeros((n, hid), dtype=np.float32)
    h = np.zeros(hid, dtype=np.float32)
    for t in (range(n - 1, -1, -1) if reverse else range(n)):
        gh = w_hh @ h + b_hh
        r = _sigmoid(gi[t, :hid] + gh[:hid])
        z = _sigmoid(gi[t, hid:2 * hid] + gh[hid:2 * hid])
        c = np.tanh(gi[t, 2 * hid:] + r * gh[2 * hid:])
        h = (1 - z) * c + z * h
        out[t] = h
    return out


def seq_predict(w: dict, p, feats: Feats):
    """学習済みの BiGRU で、HGB の確率を補正する（numpy だけ）。"""
    import numpy as np

    if len(p) == 0:
        return p
    x = seq_inputs(p, feats)
    h = np.hstack([_gru_np(x, w["w_ih"], w["w_hh"], w["b_ih"], w["b_hh"], False),
                   _gru_np(x, w["w_ih_r"], w["w_hh_r"], w["b_ih_r"], w["b_hh_r"], True)])
    logits = h @ w["lin_w"].T + w["lin_b"] + np.log(np.clip(p, _LOGP_FLOOR, 1.0))
    logits -= logits.max(axis=1, keepdims=True)
    e = np.exp(logits)
    return e / e.sum(axis=1, keepdims=True)


def train_seq(samples: Sequence[tuple[Any, Feats, Sequence[int], str]], *, seed: int, max_epochs: int = 60,
              patience: int = 8, valid_ratio: float = 0.15, log: Any = None) -> dict:
    """samples: (HGB の確率（交差検証の予測）, 特徴量, 正解のラベル番号（採点しない行は -100）, グループ)。
    グループ単位で検証を取り分けて、エポック数を打ち切りで決め、全部で学習し直す。出力層は 0 で始めるので、
    学習の前は HGB の確率そのもの（少ないデータで、元より悪くなりにくい）。"""
    import numpy as np
    import torch

    torch.set_num_threads(compute_threads())
    data = [(torch.from_numpy(seq_inputs(p, f)), torch.from_numpy(np.log(np.clip(p, _LOGP_FLOOR, 1.0))).float(),
             torch.tensor(list(y), dtype=torch.long), g) for p, f, y, g in samples if len(p)]
    d_in = len(LABELS) + len(SEQ_FEATS)

    class Net(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.gru = torch.nn.GRU(d_in, SEQ_HIDDEN, batch_first=True, bidirectional=True)
            self.drop = torch.nn.Dropout(0.1)
            self.lin = torch.nn.Linear(2 * SEQ_HIDDEN, len(LABELS))
            torch.nn.init.zeros_(self.lin.weight)
            torch.nn.init.zeros_(self.lin.bias)

        def forward(self, xs, logps, lens):
            packed = torch.nn.utils.rnn.pack_padded_sequence(xs, lens, batch_first=True, enforce_sorted=False)
            h, _ = self.gru(packed)
            h, _ = torch.nn.utils.rnn.pad_packed_sequence(h, batch_first=True, total_length=xs.shape[1])
            return self.lin(self.drop(h)) + logps

    def batches(items, rng):
        order = rng.permutation(len(items)) if rng is not None else np.arange(len(items))
        for s in range(0, len(order), 16):
            chunk = [items[i] for i in order[s:s + 16]]
            lens = torch.tensor([len(c[0]) for c in chunk])
            xs = torch.nn.utils.rnn.pad_sequence([c[0] for c in chunk], batch_first=True)
            lp = torch.nn.utils.rnn.pad_sequence([c[1] for c in chunk], batch_first=True)
            ys = torch.nn.utils.rnn.pad_sequence([c[2] for c in chunk], batch_first=True, padding_value=-100)
            yield xs, lp, ys, lens

    def run(train_items, valid_items, epochs: int):
        torch.manual_seed(seed)
        rng = np.random.default_rng(seed)
        net = Net()
        opt = torch.optim.Adam(net.parameters(), lr=3e-3, weight_decay=1e-4)
        loss_f = torch.nn.CrossEntropyLoss(ignore_index=-100, reduction="sum")
        best, best_ep, bad = float("inf"), epochs, 0
        for ep in range(1, epochs + 1):
            net.train()
            for xs, lp, ys, lens in batches(train_items, rng):
                opt.zero_grad()
                out = net(xs, lp, lens)
                n_valid = max(int((ys != -100).sum()), 1)
                loss = loss_f(out.reshape(-1, len(LABELS)), ys.reshape(-1)) / n_valid
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
            if valid_items:
                net.eval()
                tot = cnt = 0.0
                with torch.no_grad():
                    for xs, lp, ys, lens in batches(valid_items, None):
                        out = net(xs, lp, lens)
                        tot += float(loss_f(out.reshape(-1, len(LABELS)), ys.reshape(-1)))
                        cnt += float((ys != -100).sum())
                v = tot / max(cnt, 1)
                if v < best - 1e-5:
                    best, best_ep, bad = v, ep, 0
                else:
                    bad += 1
                    if bad >= patience:
                        break
        return net, best_ep

    groups = sorted({d[3] for d in data})
    epochs = max_epochs // 2
    if len(groups) >= 5:
        rng = np.random.default_rng(seed)
        valid_g = set(rng.choice(groups, size=max(1, int(len(groups) * valid_ratio)), replace=False).tolist())
        _, epochs = run([d for d in data if d[3] not in valid_g], [d for d in data if d[3] in valid_g], max_epochs)
    net, _ = run(data, [], epochs)
    if log:
        log(f"BiGRU のエポック数: {epochs}")
    sd = {k: v.detach().numpy().astype("float32") for k, v in net.state_dict().items()}
    return {"w_ih": sd["gru.weight_ih_l0"], "w_hh": sd["gru.weight_hh_l0"], "b_ih": sd["gru.bias_ih_l0"],
            "b_hh": sd["gru.bias_hh_l0"], "w_ih_r": sd["gru.weight_ih_l0_reverse"],
            "w_hh_r": sd["gru.weight_hh_l0_reverse"], "b_ih_r": sd["gru.bias_ih_l0_reverse"],
            "b_hh_r": sd["gru.bias_hh_l0_reverse"], "lin_w": sd["lin.weight"], "lin_b": sd["lin.bias"],
            "epochs": np.array(epochs)}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _model_runtime():
    from importlib.metadata import version

    return {name: version(name) for name in ("numpy", "scipy", "scikit-learn", "joblib")}


def _lib_versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    out = {"python": sys.version.split()[0]}
    for name in ("numpy", "scikit-learn", "joblib", "sentence-transformers", "torch", "sudachipy",
                 "sudachidict_core"):
        try:
            out[name] = version(name)
        except PackageNotFoundError:
            pass
    return out


class NoiseModel:
    """学習済みの行分類器（HGB ＋ n-gram LR ＋ 任意で メールの構成比・CRF・埋め込みの MLP・BiGRU ＋ 遷移確率）。"""

    FILES = ("hgb.joblib", "ngram.joblib", "meta.json")
    OPTIONAL_FILES = ("emb_head.joblib", "seq.npz", "mail_share.npz", "crf.crfsuite")

    def __init__(self, booster: Any, feature_names: list[str], ngram: NgramLR | None, trans, start, *,
                 feature_set: str, kind: str = "hgb", info: dict | None = None,
                 emb: EmbedMLP | None = None, seq: dict | None = None, mail: MailShare | None = None,
                 crf: LineCRF | None = None, crf_weight: float = 0.5) -> None:
        self.booster = booster
        self.feature_names = feature_names
        self.ngram = ngram
        self.trans = trans
        self.start = start
        self.feature_set = feature_set
        self.kind = kind
        self.info = info or {}
        self.emb = emb
        self.seq = seq
        self.mail = mail
        self.crf = crf
        self.crf_weight = crf_weight
        self.cv: dict = {}
        self.meta_digest = ""
        self._plans: dict[tuple[str, ...], list] = {}

    @property
    def files(self) -> tuple[str, ...]:
        return (self.FILES + (("emb_head.joblib",) if self.emb else ()) + (("seq.npz",) if self.seq else ())
                + (("mail_share.npz",) if self.mail else ()) + (("crf.crfsuite",) if self.crf else ()))

    def _plan(self, names: tuple[str, ...]) -> list:
        """特徴量の列を、モデルの列の並びに写す手順（特徴量の名前の並びごとに 1 回だけ作る）。"""
        import numpy as np

        plan = self._plans.get(names)
        if plan is None:
            expected = line_features([], LineStats.build([]), "", feature_set=self.feature_set).names
            if names != expected or len(set(self.feature_names)) != len(self.feature_names):
                raise ValueError("incompatible feature names or column order")
            pos = {c: j for j, c in enumerate(names)}
            missing: list[str] = []
            srcs: dict[str, tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
            for dst, c in enumerate(self.feature_names):
                for key, cols in STACK_COLS.items():
                    if c in cols:
                        srcs[key][0].append(dst)
                        srcs[key][1].append(cols.index(c))
                        break
                else:
                    if c not in pos:
                        missing.append(c)
                        continue
                    srcs["f"][0].append(dst)
                    srcs["f"][1].append(pos[c])
            if missing:
                # 黙って -1 で埋めると、列名を変えた・特徴量の組が違うモデルが、壊れたまま動く
                raise ValueError(f"モデルの列が特徴量にありません（{len(missing)} 列。例: {missing[:5]}）。"
                                 "モデルとコードの版が合っていません")
            plan = [(k, np.array(d), np.array(s)) for k, (d, s) in srcs.items()]
            self._plans[names] = plan
        return plan

    def matrix(self, feats: Feats, stacked: dict[str, Any]):
        """モデルの列の並びの行列。モデルの列が特徴量に無ければ止まる（_plan）。"""
        import numpy as np

        out = np.full((len(feats), len(self.feature_names)), -1.0, dtype=np.float32)
        for key, dst, src in self._plan(feats.names):
            arr = feats.x if key == "f" else stacked[key]
            out[:, dst] = arr[:, src]
        return out

    def stacked(self, texts: Sequence[str], feats: Feats | None = None) -> dict[str, Any]:
        out = {"ng": ngram_context(self.ngram.predict(texts))}
        if self.emb is not None:
            out["emb"] = ngram_context(self.emb.predict(texts))
        if self.mail is not None:
            if feats is None:
                raise ValueError("メールの構成比には、特徴量が要ります")
            out["mail"] = self.mail.lines(feats.x, out["ng"])
        return out

    def blend(self, p, feats: Feats):
        """CRF があれば、その周辺確率と平均する。"""
        if self.crf is None or len(p) == 0:
            return p
        return (1 - self.crf_weight) * p + self.crf_weight * self.crf.predict(p, feats)

    def booster_proba(self, feats: Feats, stacked: dict[str, Any]):
        return predict_booster(self.booster, self.kind, self.matrix(feats, stacked))

    def warm(self, texts: Sequence[str]) -> None:
        """埋め込みを、まとめて先に計算する（1 通ずつだと、まとめて計算する速さを活かせない）。"""
        if self.emb is not None and texts:
            self.emb.embedder.encode(texts)

    def predict(self, feats: Feats, texts: Sequence[str], *, smooth: float = 0.0):
        """行ごとのラベルの確率。BiGRU があればそれで補正し（平滑化はしない）、無ければ前後平滑化（smooth）。"""
        import numpy as np

        if len(feats) == 0:
            return np.zeros((0, len(LABELS)))
        p = valid_proba(self.booster_proba(feats, self.stacked(texts, feats)), len(feats))
        if self.crf is not None:
            return valid_proba(self.blend(p, feats), len(feats))
        if self.seq is not None:
            return valid_proba(seq_predict(self.seq, p, feats), len(feats))
        return valid_proba(smooth_proba(p, self.trans, self.start, smooth), len(feats))

    def save(self, out: Path) -> None:
        import joblib
        import numpy as np

        if self.seq is not None and self.crf is not None:
            raise ValueError("incompatible sequence components")
        if self.kind != "hgb":
            raise ValueError("保存できるのは hgb のモデルだけです")
        if (out / "model.txt").exists():
            raise ValueError("use a fresh model directory")
        if any((out / part).exists() for part in set(self.OPTIONAL_FILES) - set(self.files)):
            raise ValueError("output contains obsolete model parts")
        out.mkdir(parents=True, exist_ok=True)
        _class_indices(self.booster)
        joblib.dump(self.booster, out / "hgb.joblib")
        # n-gram はベクトル化器と LR のみ保存する。このモジュールのクラス（NgramLR）ごと保存すると、
        # スクリプトとして実行したとき「__main__.NgramLR」として記録され、chatbot から import して読むと失敗する
        joblib.dump({"vec": self.ngram.vec, "lr": self.ngram.lr}, out / "ngram.joblib")
        if self.emb is not None:
            joblib.dump({"clf": self.emb.clf}, out / "emb_head.joblib")
        if self.seq is not None:
            np.savez(out / "seq.npz", **self.seq)
        if self.mail is not None:
            np.savez(out / "mail_share.npz", **self.mail.w)
        if self.crf is not None:
            (out / "crf.crfsuite").write_bytes(self.crf.blob)
        embed = self.emb.embedder if self.emb is not None else None
        embed_meta = ({"name": embed.model_dir.name, "digest": embed.digest, "prefix": embed.prefix,
                       "max_chars": EMB_MAX_CHARS} if embed is not None else None)
        meta = {**self.info, "rounds": int(self.booster.n_iter_), "format": "mail-hgb-v1", "runtime": _model_runtime(),
                "class_indices": _class_indices(self.booster).tolist(), "embed": embed_meta, "n_features": len(self.feature_names), "seq": self.seq is not None, "sudachi": False, "version": VERSION, "kind": self.kind, "feature_set": self.feature_set, "labels": list(LABELS),
                "feature_names": self.feature_names, "trans": self.trans.tolist(), "start": self.start.tolist(),
                "files": list(self.files), "crf_weight": self.crf_weight,
                "crf_params": self.crf.params if self.crf else None}
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        (out / "SHA256SUMS").write_text("".join(f"{_sha256(out / n)}  {n}\n" for n in self.files), encoding="utf-8")

    @classmethod
    def load(cls, folder: Path, sums: Path, *, embed_model: Path | None = None,
             emb_cache: Path | None = None) -> NoiseModel:
        """信頼できる SHA-256 の一覧（sums）と照合してから読む。一致しなければ、読まずに止まる。

        joblib は pickle 形式で、読むだけでコードが動きうる。一覧がモデルと同じフォルダにあると、
        モデルを書き換えられる人は一覧も書き換えられるので、差し替えを防げない。そのため、一覧はモデルの
        フォルダの外（学習した人が別に保管したもの）を指定させ、フォルダの中の一覧は受け付けない。
        照合した後にファイルを開き直すと、その間に差し替えられうるので、照合したバイト列そのものから読み込む。
        """
        import io

        import joblib
        import numpy as np

        folder, sums = folder.resolve(), sums.resolve()
        if not sums.is_file():
            raise SystemExit(f"[中止] 識別値の一覧がありません: {sums}")
        if folder == sums.parent or folder in sums.parents:
            raise SystemExit(f"[中止] 識別値の一覧が、モデルのフォルダの中にあります: {sums}。"
                             "差し替えを防げないので、学習した人が別に保管した一覧を --model-sums で指定してください")
        expected = {}
        for no, row in enumerate(sums.read_text(encoding="utf-8").splitlines(), 1):
            if not row.strip():
                continue
            parts = row.split(maxsplit=1)
            if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
                raise SystemExit(f"[中止] 識別値の一覧の {no} 行目の形が不正です: {sums}（読み込みません）")
            name = parts[1].strip().lstrip("*")
            if name in expected:
                raise SystemExit("[中止] duplicate digest entry")
            expected[name] = parts[0].lower()
        blobs: dict[str, bytes] = {}

        def read(name: str) -> bytes:
            path = folder / name
            if name not in expected or not path.is_file():
                raise SystemExit(f"[中止] モデルのファイルか、その識別値がありません: {path}（読み込みません）")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != expected[name]:
                raise SystemExit(f"[中止] 識別値が一致しません: {path}（差し替え・破損の可能性。読み込みません）")
            return data

        # meta.json を先に照合し、その中の部品の一覧（照合済み）に従って、残りを照合する
        blobs["meta.json"] = read("meta.json")
        meta = json.loads(blobs["meta.json"].decode("utf-8"))
        if (meta.get("version") != VERSION or meta.get("kind") != "hgb" or meta.get("sudachi") is not False
                or meta.get("feature_set") not in FEATURE_SETS or meta.get("labels") != list(LABELS)):
            raise SystemExit("[中止] incompatible model metadata or morphology")
        classes = meta.get("class_indices")
        if (meta.get("format") != "mail-hgb-v1" or meta.get("runtime") != _model_runtime()
                or not isinstance(classes, list) or len(classes) < 2
                or any(type(c) is not int or not 0 <= c < len(LABELS) for c in classes)
                or classes != sorted(set(classes)) or classes[0] != 0):
            raise SystemExit("[中止] incompatible classifier or runtime")
        files = meta.get("files")
        if not isinstance(files, list) or len(files) != len(set(files)) or set(files) != set(expected):
            raise SystemExit("[中止] inconsistent model manifest")
        allowed = set(cls.FILES) | set(cls.OPTIONAL_FILES)
        if not set(cls.FILES) <= set(files) or not set(files) <= allowed:
            raise SystemExit(f"[中止] モデルの部品の一覧が不正です: {files}")
        base = line_features([], LineStats.build([]), "", feature_set=meta["feature_set"]).names
        stacks = {"ng": True}
        if "emb_head.joblib" in files:
            stacks["emb"] = True
        if "mail_share.npz" in files:
            stacks["mail"] = True
        names = meta.get("feature_names")
        if (meta.get("n_features") != len(base) + len(_stack_names(stacks)) or names != [*base, *_stack_names(stacks)] or len(names) != len(set(names))
                or bool(meta.get("embed")) != ("emb_head.joblib" in files)
                or meta.get("seq") is not ("seq.npz" in files)
                or ("seq.npz" in files and "crf.crfsuite" in files)
                or not 0 <= meta.get("crf_weight", -1) <= 1
                or (meta.get("crf_params") is not None) != ("crf.crfsuite" in files)):
            raise SystemExit("[中止] incompatible feature schema or model parts")
        for key, shape in (("trans", (len(LABELS), len(LABELS))), ("start", (len(LABELS),))):
            values = np.asarray(meta.get(key), dtype=float)
            if (values.shape != shape or not np.isfinite(values).all() or (values < 0).any()
                    or not np.allclose(values.sum(axis=-1), 1.0)):
                raise SystemExit("[中止] incompatible transition parameters")
        if any((folder / part).exists() for part in allowed - set(files)):
            raise SystemExit("[中止] undeclared model components")
        if "emb_head.joblib" in files:
            embed = meta["embed"]
            if not isinstance(embed, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(embed.get("digest", ""))):
                raise SystemExit("[中止] invalid embedding metadata")
            if embed_model is None:
                raise SystemExit("[中止] --embed-model required")
            embedder = LineEmbedder(embed_model, prefix=embed.get("prefix", EMB_PREFIX), cache_path=emb_cache)
            if embedder.digest != embed["digest"]:
                raise SystemExit("[中止] embedding digest mismatch")
        smooth = meta.get("smooth", 0.0)
        if type(smooth) not in (float, int) or not 0 <= smooth <= 1:
            raise ValueError("invalid smoothing parameter")
        prior = meta.get("training_provenance")
        if prior is not None and (not isinstance(prior, dict) or set(prior) != {"texts", "senders"}
                or any(not isinstance(values, list) or any(not isinstance(v, str) or
                       not re.fullmatch(r"[0-9a-f]{64}", v) for v in values) for values in prior.values())):
            raise ValueError("invalid training provenance")
        for name in files:
            if name not in blobs:
                blobs[name] = read(name)
        if tuple(meta["labels"]) != LABELS:
            raise SystemExit("[中止] モデルのラベルの並びが、このコードと違います")
        if meta.get("feature_set", "plus") not in FEATURE_SETS:
            raise SystemExit(f"[中止] このコードが知らない特徴量の組です: {meta.get('feature_set')}")
        from sklearn.ensemble import HistGradientBoostingClassifier

        booster = joblib.load(io.BytesIO(blobs["hgb.joblib"]))
        if (type(booster) is not HistGradientBoostingClassifier
                or booster.n_features_in_ != len(meta["feature_names"])
                or _class_indices(booster).tolist() != classes
                or booster.n_iter_ != meta.get("rounds")):
            raise SystemExit("[中止] incompatible classifier columns, labels or iterations")
        skip = ("n_features", "version", "feature_names", "trans", "start", "labels", "kind", "feature_set", "files",
                "crf_weight", "crf_params", "sudachi")
        info = {k: v for k, v in meta.items() if k not in skip}
        parts = joblib.load(io.BytesIO(blobs["ngram.joblib"]))
        ngram = NgramLR.__new__(NgramLR)
        ngram.vec, ngram.lr = parts["vec"], parts["lr"]
        emb = None
        if "emb_head.joblib" in files:
            emb = EmbedMLP(embedder)
            emb.clf = joblib.load(io.BytesIO(blobs["emb_head.joblib"]))["clf"]
        seq = None
        if "seq.npz" in files:
            with np.load(io.BytesIO(blobs["seq.npz"]), allow_pickle=False) as z:
                seq = {k: z[k] for k in z.files}
        mail = None
        if "mail_share.npz" in files:
            with np.load(io.BytesIO(blobs["mail_share.npz"]), allow_pickle=False) as z:
                mail = MailShare()
                mail.w = {k: z[k] for k in z.files}
        crf = LineCRF.from_bytes(blobs["crf.crfsuite"], meta.get("crf_params")) if "crf.crfsuite" in files else None
        model = cls(booster, list(meta["feature_names"]), ngram, np.array(meta["trans"]), np.array(meta["start"]),
                    feature_set=meta["feature_set"], info=info, emb=emb, seq=seq, mail=mail, crf=crf,
                    crf_weight=float(meta.get("crf_weight", 0.5)))
        model.meta_digest = expected["meta.json"]       # 方針ファイル（calibrate）との対応の確認に使う
        return model


def compute_threads() -> int:
    """計算のスレッド数。既定は物理コア数（論理 CPU の半分）。全論理 CPU（ハイパースレッド込み）で OpenMP を回すと、
    スレッド数の影響は実行環境で測定する。
    環境変数 MAIL_INGEST_THREADS で上書きできる。"""
    env = os.environ.get("MAIL_INGEST_THREADS", "")
    if env.isdigit() and int(env) > 0:
        return int(env)
    return max(1, (os.cpu_count() or 2) // 2)


HGB_SPACE = {"max_leaf_nodes": [7, 15, 31], "min_samples_leaf": [5, 8, 20],
             "l2_regularization": [0.0, 1.0, 5.0], "learning_rate": [0.03, 0.06, 0.1]}


def _class_indices(model):
    import numpy as np

    classes = np.asarray(model.classes_)
    if (classes.ndim != 1 or classes.dtype.kind not in "iu" or len(classes) < 2
            or len(set(classes)) != len(classes) or (classes < 0).any()
            or (classes >= len(LABELS)).any() or 0 not in classes):
        raise ValueError("invalid label mapping or missing body class")
    return classes


def _aligned(model, values, count):
    import numpy as np

    indices = _class_indices(model)
    if np.shape(values) != (count, len(indices)):
        raise ValueError("probability column count mismatch")
    result = np.zeros((count, len(LABELS)), dtype=float)
    result[:, indices] = values
    return valid_proba(result, count)


def _stages(x, y, tr, va, params, seed, top, step):
    # One fit per group fold. Never split individual lines for early stopping.
    if step < 1 or top < 1:
        raise ValueError("invalid iteration grid")
    model = train_booster(x[tr], y[tr], kind="hgb", seed=seed, rounds=top, params=params)
    validation = x[va]
    for iteration, values in enumerate(model.staged_predict_proba(validation), 1):
        if iteration % step == 0 or iteration == top:
            yield iteration, _aligned(model, values, len(va))


def max_rounds_for(params: dict | None) -> int:
    """学習率に合わせた木の本数の上限（学習率 0.06 で HGB_MAX_ROUNDS）。"""
    lr = float((params or {}).get("learning_rate", HGB_PARAMS["learning_rate"]))
    return min(2400, int(HGB_MAX_ROUNDS * HGB_PARAMS["learning_rate"] / lr))


def tune_hgb(x, y, row_groups, row_mails, *, seed: int, n_candidates: int, time_budget: float | None = None,
             inner_folds: int = 3, budget: float = BODY_FP_BUDGET, step: int = HGB_ROUND_STEP) -> tuple[dict, list]:
    """HGB のハイパーパラメータを、内側の交差検証の R@budget で探す（無作為な候補 ＋ 逐次半減）。
    既定の設定を必ず候補に入れる。木の本数は、候補ごとに最良の本数で比べる。"""
    import numpy as np
    from sklearn.model_selection import GroupKFold

    groups, mails = np.asarray(row_groups), np.asarray(row_mails)
    folds = list(GroupKFold(n_splits=min(inner_folds, len(np.unique(groups)))).split(x, y, groups))
    default = {k: HGB_PARAMS[k] for k in HGB_SPACE}
    cands = na.sample_candidates(HGB_SPACE, n_candidates, seed=seed, default=default)

    def score(params: dict, f: int) -> float:
        tr, va = folds[f]
        top = max_rounds_for(params)
        n_m = len(np.unique(mails[va]))
        is_noise = (y[va] != 0).tolist()
        best = 0.0
        for _, p in _stages(x, y, tr, va, params, seed, top, step):
            best = max(best, recall_at_budget((1 - p[:, 0]).tolist(), is_noise, n_m, (budget,))[f"R@{budget:g}"])
        return best

    best, record = na.successive_halving(cands, score, len(folds), time_budget=time_budget, log=_log)
    record.sort(key=lambda r: -(r["mean"] or 0))
    return best, record[:10]


def select_rounds(x, y, row_groups, row_mails, *, seed: int, max_rounds: int | None = None,
                  step: int = HGB_ROUND_STEP, budget: float = BODY_FP_BUDGET, inner_folds: int = 3,
                  tol: float = 0.002, params: dict | None = None) -> tuple[int, dict]:
    """木の数を、学習側の内側の交差検証（評価と同じ単位で分ける）で決める。基準は対数損失ではなく、
    本文誤削除を 100 通あたり budget 行に抑えたときの再現率（R@budget）。
    最良から tol 以内の、最も少ない本数を選ぶ。
    返り値: (本数, {"curve": 本数ごとの R@budget, "oof": その本数での検証の確率, "y": 正解, "mails": メール番号})"""
    import numpy as np
    from sklearn.model_selection import GroupKFold

    groups = np.asarray(row_groups)
    mails = np.asarray(row_mails)
    n_groups = len(np.unique(groups))
    if n_groups < 2:
        return HGB_ROUNDS, {}
    max_rounds = max_rounds or max_rounds_for(params)
    grid = [*range(step, max_rounds, step), max_rounds]
    oof = {r: np.zeros((len(y), len(LABELS))) for r in grid}
    for tr, va in GroupKFold(n_splits=min(inner_folds, n_groups)).split(x, y, groups):
        for r, values in _stages(x, y, tr, va, params, seed, max_rounds, step):
            oof[r][va] = values
    is_noise = y != 0
    n_mails = len(np.unique(mails))
    curve = {r: recall_at_budget(1 - oof[r][:, 0], is_noise, n_mails, (budget,))[f"R@{budget:g}"] for r in grid}
    best = max(curve.values())
    rounds = min(r for r, v in curve.items() if v >= best - tol)
    return rounds, {"curve": curve, "oof": oof[rounds], "y": y, "mails": mails}


def calibrate_policy(proba, y, mails, *, budget: float = BODY_FP_BUDGET, flag_budget: float = FLAG_BUDGET,
                     per_label: bool = False) -> DecisionPolicy:
    """交差検証の確率（学習に使っていない行の確率）から、判定の方針を決める。
    remove: 本文誤削除が 100 通あたり budget 行まで。per_label なら、その予算を予測ラベルの間に配分する。
    flag（残して印を付ける）: flag_budget 行までに広げたときに当たる行。"""
    import numpy as np

    if proba is None or len(proba) == 0:
        return DecisionPolicy(remove_at=nd.NO_REMOVE)
    proba = valid_proba(proba, len(y))
    labels = [LABELS[int(k) + 1] for k in proba[:, 1:].argmax(axis=1)]
    return na.calibrate_scores((1 - proba[:, 0]).tolist(), labels, (np.asarray(y) != 0).tolist(),
                               len(np.unique(mails)), budget=budget, flag_budget=flag_budget, per_label=per_label)


def set_policies(info: dict, proba, y, mails) -> None:
    """共通しきい値の方針（policy）と、ラベルごとのしきい値の方針（policy_label）を、両方 info に入れる。"""
    info["policy"] = calibrate_policy(proba, y, mails).to_dict()
    info["policy_label"] = calibrate_policy(proba, y, mails, per_label=True).to_dict()


def train_booster(x, y, *, kind: str, seed: int, rounds: int = HGB_ROUNDS, params: dict | None = None):
    if kind == "hgb":
        from sklearn.ensemble import HistGradientBoostingClassifier

        options = {**HGB_PARAMS, **(params or {})}
        model = HistGradientBoostingClassifier(max_iter=rounds, random_state=seed,
                                                early_stopping=False, **options).fit(x, y)
        _class_indices(model)
        return model
    if kind == "catboost":
        from catboost import CatBoostClassifier

        return CatBoostClassifier(iterations=rounds, learning_rate=0.1, depth=6, random_seed=seed,
                                  loss_function="MultiClass", verbose=False).fit(x, y)
    raise ValueError(f"未知のモデル: {kind}")


def predict_booster(model: Any, kind: str, x):
    import numpy as np

    if kind not in ("hgb", "catboost"):
        raise ValueError("unknown classifier")
    if not len(x):
        return np.empty((0, len(LABELS)))
    return _aligned(model, model.predict_proba(x), len(x))


# =============================================================================
# 7. 行ごとの判定（推論と評価で同じ関数を使う）
# =============================================================================
@dataclass(frozen=True)
class Profile:
    name: str
    force_contact: frozenset[str] | None   # 規則で必ず消す連絡先の種別（None = すべて）
    force_greet: frozenset[str]            # 規則で必ず消す挨拶の種別
    protect_contact: frozenset[str]        # モデルが消すと判定しても残す連絡先の種別
    protect_greet: frozenset[str]          # モデルが消すと判定しても残す挨拶の種別
    force_hdr_cont: bool = True


# 規則で消す挨拶は定型句だけの行に限る。名乗り・お礼・詫びは業務情報を含み得るため、モデル判定の対象とする。
PROFILES = {
    # 学習データ用: 連絡先・日時だけの行、挨拶の定型句は、規則で必ず消す
    "training": Profile("training", None, frozenset({"greet.phrase"}), frozenset(), frozenset()),
    # 不正検知の証拠用: 日時だけの行、お礼・詫びの行は残す（いつ・誰が・何を謝ったかが証拠になりうる）
    "evidence": Profile("evidence", frozenset({"qhdr"}), frozenset({"greet.phrase"}),
                        frozenset({"datetime"}), frozenset({"greet.thanks"})),
}

_RE_NOTICE_AFTER_HDR = re.compile(r"上記(の)?メール|パスワード|password|解凍|ダウンロード|転送しました|送信しました", re.I)


def structural_lines(lines: Sequence[Line], units: Sequence[Unit]) -> set[int]:
    """必ず除く引用ヘッダの行。パスワード通知・転送通知の中に表示された元メールの項目（直後 6 行に通知の文がある塊）は
    引用ヘッダではない（本文として扱い、モデルに判定させる）。"""
    out: set[int] = set()
    for u in units:
        hdr = sorted(u.header_lines)
        if not hdr:
            continue
        after = range(hdr[-1] + 1, min(hdr[-1] + 7, len(lines)))
        if any(_RE_NOTICE_AFTER_HDR.search(lines[k].nb) for k in after):
            continue
        out.update(hdr)
    return out


@dataclass
class Decision:
    keep: bool
    label: str
    score: float
    reason: str
    kept_text: str = ""
    removed_text: str = ""
    flag: bool = False          # 残すが、ノイズの疑いがある（確信度が中間の帯）

    @property
    def partial(self) -> bool:
        return self.keep and bool(self.removed_text)


def _sentence_split(ln: Line, d: Decision, profile: Profile, forced: str) -> Decision:
    """挨拶と本文が同居する行で、挨拶の文だけを落とす。"""
    sents = split_sentences(ln.body)
    if len(sents) < 2:
        return d
    kinds = [greet_kind(nfkc(s)) for s in sents]
    is_g = [bool(k) and k not in profile.protect_greet for k in kinds]
    subst = [not g and len(nfkc(s)) >= 6 and bool(re.search(r"[ぁ-んァ-ヶ一-龥]", s)) for s, g in zip(sents, is_g)]
    if not any(is_g) or all(is_g):
        return d
    kept = "".join(s for s, g in zip(sents, is_g) if not g)
    dropped = "".join(s for s, g in zip(sents, is_g) if g)
    if not d.keep and (d.label in ("greeting", "body") or forced.startswith("rule:greet")) and any(subst):
        return Decision(True, d.label, d.score, "partial:greet", kept, dropped)
    if d.keep:
        return Decision(True, d.label, d.score, "partial:greet", kept, dropped)
    return d


def forced_rule(nb: str, hdr_addr_cont: bool, profile: Profile) -> str:
    """行に当たる強制規則の名前（contact:種別 / greet.phrase など / hdr_addr_cont）。当たらなければ空文字。"""
    ck, gk = contact_kind(nb), greet_kind(nb)
    if ck and (profile.force_contact is None or ck in profile.force_contact):
        return f"contact:{ck}"
    if gk and gk in profile.force_greet:
        return gk
    if hdr_addr_cont and profile.force_hdr_cont:
        return "hdr_addr_cont"
    return ""


def audit_mail_rules(mails: Sequence[GoldMail], feats: dict[int, Feats], profile: Profile, *,
                     min_precision: float = 0.98) -> tuple[dict, list[str]]:
    """正解のあるメールで、強制規則の適合率を測り、目標を下回ると言える規則を止める。
    連絡先と構造ヘッダを含めて点検する。"""
    hits, noise = [], []
    for m in mails:
        f = feats[m.idx]
        hc = f.col("header.address_continued")
        structural = structural_lines(m.lines, m.units)
        for i in range(min(m.limit, len(m.lines))):
            ln = m.lines[i]
            if subject_line(ln.nb):
                continue
            hits.append("structure:header" if i in structural else forced_rule(ln.nb, bool(hc[i]), profile))
            noise.append(m.labels[i] != "body")
    audit = na.audit_rules(hits, noise, min_precision=min_precision)
    return {k: v.to_dict() for k, v in audit.items()}, sorted(k for k, v in audit.items() if not v.enabled)


_PROTECTED_FACT = re.compile(
    r"差し戻し|却下|撤回|承認不可|未決裁|発注停止|要再提出|"
    r"(?<![0-9.])[0-9]+(?:[.][0-9]+)?[ ]*(?:kg|mg|ml|個|缶|台|本|箱)[ ]*(?:以下|以上|未満|以内|超過)|"
    r"未承認|禁止|取消|取り消|訂正|保留|条件|期限|緊急|まで|ない|ません|場合|[¥￥$]|\d[\d,]*円|"
    r"[a-z]+[-_]\d|do not|not approved|cancel|pending|deadline|emergency|unless|only if", re.I)


def valid_proba(values, n_rows):
    import numpy as np

    p = np.asarray(values, dtype=float)
    if (p.shape != (n_rows, len(LABELS)) or not np.isfinite(p).all() or (p < 0).any()
            or (p > 1).any() or not np.allclose(p.sum(axis=1), 1, rtol=0, atol=1e-6)):
        raise ValueError("invalid class probabilities")
    return p


def decide_lines(lines: Sequence[Line], proba, hdr_addr_cont: Sequence[float], *, profile: Profile,
                 threshold: float | DecisionPolicy = 0.9, sentence_split: bool = False,
                 structural: set[int] | None = None, protect_chat: bool = True,
                 disabled_rules: Iterable[str] = (), offline: bool = False) -> list[Decision]:
    """行ごとに、消す・印を付けて残す・残すを決める。threshold は数値（消すしきい値だけ）か DecisionPolicy。
    structural は、必ず除く引用ヘッダの行（structural_lines。項目は Meta に移す）。"""
    pol = threshold if isinstance(threshold, DecisionPolicy) else DecisionPolicy(remove_at=float(threshold))
    disabled = frozenset(disabled_rules)
    structural = set() if "structure:header" in disabled else (structural or set())
    out: list[Decision] = []
    proba = valid_proba(proba, len(lines))
    score = 1 - proba[:, 0]
    arg = proba.argmax(axis=1) if len(proba) else []
    arg_noise = proba[:, 1:].argmax(axis=1) + 1 if len(proba) else []
    for i, ln in enumerate(lines):
        nb = ln.nb
        if subject_line(nb):
            out.append(Decision(True, "quote_header", float(score[i]), "keep:subject", ln.body, ""))
            continue
        ck, gk = contact_kind(nb), greet_kind(nb)
        rule = "structure:header" if i in structural else forced_rule(nb, bool(hdr_addr_cont[i]), profile)
        forced = f"rule:{rule}" if rule and rule not in disabled else ""
        protect = ((protect_chat and protected_chat(nb)) or (ck in profile.protect_contact)
                   or (gk in profile.protect_greet))
        s = float(score[i])
        noise_lab = LABELS[int(arg_noise[i])]
        act = decide(s, noise_lab, pol)
        protect = protect or bool(_PROTECTED_FACT.search(nb))
        if arg[i] == 0 or protect:
            d = Decision(True, LABELS[int(arg[i])], s, "protect" if protect else "model:keep", ln.body, "")
        elif act == nd.REMOVE and offline and profile.name == "training":
            d = Decision(False, noise_lab, s, forced or f"model:{noise_lab}", "", ln.text)
            if sentence_split:
                d = _sentence_split(ln, d, profile, forced)
        elif act != nd.KEEP:
            d = Decision(True, noise_lab, s, f"flag:{noise_lab}", ln.body, "", flag=True)
        else:
            d = Decision(True, noise_lab, s, "model:keep", ln.body, "")
        out.append(d)
    return out


# =============================================================================
# 8. 学習データ（目視ゴールド。データとしてだけ読む）と、学習・評価
# =============================================================================
@dataclass
class GoldMail:
    idx: int
    text: str
    sender: str
    split: str
    corpus: str
    labels: list[str]
    limit: int
    lines: list[Line] = field(default_factory=list)
    units: list[Unit] = field(default_factory=list)
    sender_aliases: tuple[str, ...] = ()


def _sep_only(ln: Line) -> bool:
    nb = ln.body.strip()
    if not nb or RE_SYMBOL_ONLY.match(nb):
        return True
    return bool(RE_SEP_RUN.search(nb)) and len(re.findall(r"[0-9A-Za-z぀-ヿ一-鿿]", nb)) <= 3


def load_gold(gold_dir: Path) -> list[GoldMail]:
    import pandas as pd

    sample = pd.read_parquet(gold_dir / "gold_sample.parquet")
    def unique_rows(pairs):
        rows = dict(pairs)
        if len(rows) != len(pairs):
            raise ValueError("duplicate gold sample key")
        return rows

    raw = json.loads((gold_dir / "gold_labels.json").read_text(encoding="utf-8"), object_pairs_hook=unique_rows)
    seen_indices = set()
    out: list[GoldMail] = []
    for k, ranges in raw.items():
        if k.startswith("_"):
            continue
        if not re.fullmatch(r"0|[1-9][0-9]*", k) or int(k) >= len(sample):
            raise ValueError("invalid gold row index")
        seen_indices.add(int(k))
        r = sample.iloc[int(k)]
        if r.get("split") not in ("train", "dev", "calibration", "test"):
            raise ValueError("invalid or missing split")
        text = r["original_text"]
        if not isinstance(text, str):
            raise ValueError("missing gold text")
        lines = split_lines(text)
        n = len(lines)
        if "n_lines" in r and r["n_lines"] != n:
            raise ValueError("gold line count mismatch")
        lab = ["body"] * n
        assigned = set()
        for a, b, t in ranges:
            t = LEGACY_LABELS.get(t, t)
            if t not in LABEL_INDEX:
                raise SystemExit(f"[中止] 未知のラベル: {t}（メール {k}）")
            if type(a) is not int or type(b) is not int or not 0 <= a <= b < n:
                raise ValueError("invalid gold line range")
            for i in range(a, b + 1):
                if i in assigned:
                    raise ValueError("duplicate gold line")
                assigned.add(i)
                lab[i] = t
        for i, ln in enumerate(lines):
            if lab[i] == "body" and _sep_only(ln):
                lab[i] = "separator"
        sender = ""
        for col in ("sender_name", "sender_email"):
            v = r.get(col)
            if isinstance(v, str) and v.strip():
                sender = v.strip().lower()
                break
        if not 0 <= r.get("limit", n) <= n or int(r.get("limit", n)) != r.get("limit", n):
            raise ValueError("invalid gold annotation limit")
        units, _ = segment_mail(lines, own_header_at_top=True)
        out.append(GoldMail(int(k), text, sender, str(r.get("split", "dev")), str(r.get("corpus", "")), lab,
                            int(r.get("limit", n)), lines, units,
                            tuple(r[col] for col in ("sender_name", "sender_email")
                                  if isinstance(r.get(col), str) and r[col].strip())))
    if len(seen_indices) != len(sample):
        raise ValueError("gold annotations missing for sample rows")
    return out


def _group(m: GoldMail, how: str) -> str:
    if how == "corpus" and m.corpus:
        return f"corpus:{m.corpus}"
    return m.sender if (how in ("sender", "corpus") and m.sender) else f"mail{m.idx}"


def _ngram_rows(mails: Sequence[GoldMail]) -> tuple[list[str], list[str]]:
    texts, labs = [], []
    for m in mails:
        for k in range(min(m.limit, len(m.lines))):
            texts.append(m.lines[k].text)
            labs.append(m.labels[k])
    return texts, labs


def stack_features(train: Sequence[GoldMail], target: Sequence[GoldMail], groups: Sequence[str], make: Any,
                   inner_folds: int = 3) -> tuple[dict[int, Any], dict[int, Any], Any]:
    """重ねる確率の列（n-gram の LR・埋め込みの MLP）を作る。学習側は内側の交差検証の予測（自分を見ていないモデル）、
    対象側は学習側全体で学習したモデルの予測。make(): fit(texts, labels) と predict(texts) を持つモデルを返す。"""
    from sklearn.model_selection import GroupKFold

    tr_out: dict[int, Any] = {}
    groups = list(groups)
    if len(set(groups)) < 2:
        groups = [f"mail{m.idx}" for m in train]     # グループが 1 つだけなら、メール単位で分ける（分けられないと例外になる）
    gk = GroupKFold(n_splits=min(inner_folds, len(set(groups))))
    for a, b in gk.split(list(range(len(train))), groups=groups):
        mdl = make().fit(*_ngram_rows([train[i] for i in a]))
        for i in b:
            m = train[i]
            tr_out[m.idx] = ngram_context(mdl.predict([ln.text for ln in m.lines]))
    full = make().fit(*_ngram_rows(train))
    tg_out = {m.idx: ngram_context(full.predict([ln.text for ln in m.lines])) for m in target}
    return tr_out, tg_out, full


def ngram_features(train: Sequence[GoldMail], target: Sequence[GoldMail], groups: Sequence[str],
                   inner_folds: int = 3) -> tuple[dict[int, Any], dict[int, Any], NgramLR]:
    return stack_features(train, target, groups, NgramLR, inner_folds)


# 特徴量の並列計算（fork できる OS だけ。子は行特徴量を計算し、HGB・torch は使わない）
_POOL: dict[str, Any] = {}


def _feat_worker(i: int) -> tuple[int, Feats]:
    m = _POOL["mails"][i]
    st = stats_with_doc(_POOL["stats"], m.text, m.sender) if _POOL["add_self"] else _POOL["stats"]
    return m.idx, line_features(m.lines, st, m.sender, feature_set=_POOL["fs"], units=m.units)


def default_jobs() -> int:
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def _can_fork() -> bool:
    return "fork" in multiprocessing.get_all_start_methods()


def _feats_for(mails: Sequence[GoldMail], stats: LineStats, feature_set: str, *,
               add_self: bool = False, jobs: int = 1) -> dict[int, Feats]:
    """add_self: 行頻度に、そのメール自身の分を足して特徴量を作る（unseen の評価側。run と同じ「自分を含む」条件にする）。"""
    if jobs > 1 and len(mails) >= 64 and _can_fork():
        _POOL.update(mails=list(mails), stats=stats, fs=feature_set, add_self=add_self)
        try:
            with multiprocessing.get_context("fork").Pool(jobs) as pool:
                return dict(pool.map(_feat_worker, range(len(mails)), chunksize=8))
        finally:
            _POOL.clear()
    return {m.idx: line_features(m.lines, stats_with_doc(stats, m.text, m.sender) if add_self else stats, m.sender,
                                 feature_set=feature_set, units=m.units) for m in mails}


def _stack_names(stacked: dict[str, dict[int, Any]]) -> list[str]:
    return [c for key in STACK_COLS if key in stacked for c in STACK_COLS[key]]


def fit_on(train: Sequence[GoldMail], feats: dict[int, Feats], stacked: dict[str, dict[int, Any]], *, kind: str,
           seed: int, feature_set: str, ngram: NgramLR | None = None, rounds: int | None = None,
           group_of: Any = None, tune: int = 0, tune_time: float | None = None) -> NoiseModel:
    """stacked: 重ねる確率の列（"ng" は必須、"emb" は任意）。メールの番号 → (行数, 3×ラベル数)。
    rounds を渡せば、その本数で学習する。None なら select_rounds で本数を選び、同じ交差検証の確率でしきい値も決める。
    group_of: 内側の交差検証を分ける単位（評価の分割と同じ単位にする。省略時はメール単位）。"""
    import numpy as np

    if not train or any(m.split != "train" for m in train):
        raise ValueError("fitting requires train split")
    names = list(next(feats[m.idx].names for m in train if len(feats[m.idx])))
    keys = [k for k in STACK_COLS if k in stacked]
    xs, ys, gs, ms = [], [], [], []
    for m in train:
        lim = min(m.limit, len(m.lines))
        if lim == 0:
            continue
        xs.append(np.hstack([feats[m.idx].x[:lim]] + [stacked[k][m.idx][:lim].astype(np.float32) for k in keys]))
        ys.extend(LABEL_INDEX[c] for c in m.labels[:lim])
        gs.extend([group_of(m) if group_of else f"mail{m.idx}"] * lim)
        ms.extend([m.idx] * lim)
    x_all, y_all = np.vstack(xs), np.array(ys)
    info: dict[str, Any] = {}
    cv: dict = {}
    params: dict | None = None
    if tune and kind == "hgb":
        # tune 個の候補（既定を含む）から、内側の交差検証で最良の設定を選ぶ
        params, record = tune_hgb(x_all, y_all, gs, ms, seed=seed, n_candidates=tune, time_budget=tune_time)
        info["hgb_params"], info["tuning"] = params, record
    if rounds is None:
        if kind == "hgb":
            rounds, cv = select_rounds(x_all, y_all, gs, ms, seed=seed, params=params)
            if cv:
                set_policies(info, cv["oof"], cv["y"], cv["mails"])
            info["round_curve"] = {str(r): round(v, 4) for r, v in cv.get("curve", {}).items()}
        else:
            rounds = HGB_ROUNDS
    booster = train_booster(x_all, y_all, kind=kind, seed=seed, rounds=rounds, params=params)
    trans, start = fit_transitions(m.labels[:min(m.limit, len(m.lines))] for m in train)
    model = NoiseModel(booster, names + _stack_names(stacked), ngram, trans, start, feature_set=feature_set, kind=kind,
                       info={"rounds": rounds, **info})
    model.cv = cv        # 交差検証の確率（CRF の学習・しきい値の校正に使う。保存しない）
    return model


def mail_share_features(train: Sequence[GoldMail], target: Sequence[GoldMail], groups: Sequence[str],
                        feats: dict[int, Feats], ng_tr: dict[int, Any], ng_tg: dict[int, Any],
                        inner_folds: int = 3) -> tuple[dict[int, Any], dict[int, Any], MailShare]:
    """メールの構成比の列（stacked["mail"]）。学習側は内側の交差検証の予測、対象側は学習側全体で学習したモデルの予測。
    ng_tr は学習側の n-gram の交差検証の確率（自分を見ていない確率）を渡す。"""
    import numpy as np
    from sklearn.model_selection import GroupKFold

    def vec(m: GoldMail, ng: dict[int, Any]):
        return mail_vector(feats[m.idx].x, ng[m.idx])

    def share(m: GoldMail):
        lim = min(m.limit, len(m.lines))
        v = np.zeros(len(LABELS))
        for c in m.labels[:lim]:
            v[LABEL_INDEX[c]] += 1
        return v / lim if lim else np.eye(len(LABELS))[0]

    xv = np.stack([vec(m, ng_tr) for m in train])
    yv = np.stack([share(m) for m in train])
    groups = list(groups)
    if len(set(groups)) < 2:
        groups = [f"mail{m.idx}" for m in train]
    tr_out: dict[int, Any] = {}
    for a, b in GroupKFold(n_splits=min(inner_folds, len(set(groups)))).split(xv, groups=groups):
        mdl = MailShare().fit(xv[a], yv[a])
        pred = mdl.predict(xv[b])
        for k, i in enumerate(b):
            tr_out[train[i].idx] = np.repeat(pred[k][None, :], len(train[i].lines), axis=0)
    full = MailShare().fit(xv, yv)
    tg_out = {m.idx: full.lines(feats[m.idx].x, ng_tg[m.idx]) for m in target}
    return tr_out, tg_out, full


CRF_WEIGHTS = (0.25, 0.5, 0.75)


def attach_crf(model: NoiseModel, train: Sequence[GoldMail], feats: dict[int, Feats], *, work_dir: Path,
               weight: float | None = None, group_of: Any = None, inner_folds: int = 3) -> NoiseModel:
    """HGB の交差検証の確率（model.cv）で CRF を学習し、model に付ける。しきい値は、CRF と平均した確率の
    交差検証の値（CRF も内側の交差検証で、自分を見ていない予測）で決め直す。返すのは複写したモデル（元は変えない）。
    weight=None なら、CRF_WEIGHTS のうち内側の交差検証の R@budget が最良の重みを選ぶ（CRF の学習は 1 回で済む）。"""
    import copy

    import numpy as np
    from sklearn.model_selection import GroupKFold

    if not model.cv:
        raise ValueError("CRF には、木の本数を選んだときの交差検証の確率が要ります（--rounds を指定しない）")
    oof, y_all, mails = model.cv["oof"], model.cv["y"], model.cv["mails"]
    by_idx = {m.idx: m for m in train}
    seqs, starts = [], {}
    pos = 0
    while pos < len(mails):
        end = pos
        while end < len(mails) and mails[end] == mails[pos]:
            end += 1
        m = by_idx[int(mails[pos])]
        f = feats[m.idx]
        seqs.append((m, oof[pos:end], Feats(f.names, f.x[:end - pos]), m.labels[:end - pos]))
        starts[m.idx] = pos
        pos = end
    groups = [group_of(m) if group_of else f"mail{m.idx}" for m, *_ in seqs]
    marg = np.array(oof, copy=True)
    for a, b in GroupKFold(n_splits=min(inner_folds, len(set(groups)))).split(seqs, groups=groups):
        crf = LineCRF().fit([seqs[i][1:] for i in a], work_dir)
        for i in b:
            m, p, f, _ = seqs[i]
            marg[starts[m.idx]:starts[m.idx] + len(p)] = crf.predict(p, f)
    is_noise = (np.asarray(y_all) != 0).tolist()
    n_mails = len(np.unique(mails))
    key = f"R@{BODY_FP_BUDGET:g}"
    curve = {w: recall_at_budget((1 - ((1 - w) * oof[:, 0] + w * marg[:, 0])).tolist(), is_noise, n_mails,
                                 (BODY_FP_BUDGET,))[key] for w in CRF_WEIGHTS}
    if weight is None:
        weight = max(CRF_WEIGHTS, key=lambda w: curve[w])
    out = copy.copy(model)
    out.info = dict(model.info)
    out.crf = LineCRF().fit([s[1:] for s in seqs], work_dir)
    out.crf_weight = weight
    set_policies(out.info, (1 - weight) * oof + weight * marg, y_all, mails)
    out.info["crf"] = True
    out.info["crf_weight_curve"] = {str(w): round(r, 4) for w, r in curve.items()}
    return out


def _stacked_for(stacked: dict[str, dict[int, Any]], idx: int) -> dict[str, Any]:
    return {k: v[idx] for k, v in stacked.items()}


def oof_booster(train: Sequence[GoldMail], feats: dict[int, Feats], stacked: dict[str, dict[int, Any]], *,
                kind: str, seed: int, feature_set: str, rounds: int, group_of: Any,
                inner_folds: int = 3) -> dict[int, Any]:
    """学習側の各メールについて、そのメールを見ていない HGB の確率（BiGRU の学習の入力。自分を見た確率で
    学習すると、実際より自信のある入力に慣れて、評価・本番で補正が効かなくなる）。"""
    from sklearn.model_selection import GroupKFold

    groups = [group_of(m) for m in train]
    if len(set(groups)) < 2:
        groups = [f"mail{m.idx}" for m in train]
    out: dict[int, Any] = {}
    for a, b in GroupKFold(n_splits=min(inner_folds, len(set(groups)))).split(list(range(len(train))), groups=groups):
        mdl = fit_on([train[i] for i in a], feats, stacked, kind=kind, seed=seed, feature_set=feature_set,
                     rounds=rounds)
        for i in b:
            m = train[i]
            out[m.idx] = mdl.booster_proba(feats[m.idx], _stacked_for(stacked, m.idx))
    return out


def fit_seq(train: Sequence[GoldMail], oof: dict[int, Any], feats: dict[int, Feats], *, seed: int,
            group_of: Any, log: Any = None) -> dict:
    samples = []
    for m in train:
        lim = min(m.limit, len(m.lines))
        y = [LABEL_INDEX[c] if k < lim and not subject_line(m.lines[k].nb) else -100 for k, c in enumerate(m.labels)]
        samples.append((oof[m.idx], feats[m.idx], y, group_of(m)))
    return train_seq(samples, seed=seed, log=log)


EVAL_CONDITIONS = (
    "train 内の OOF と独立 dev を採点し、件名行を分母から外す。"
    "本文の正解は連絡先を含めて本文として数える。行頻度は学習側と評価中の一通だけから算出する。")


def score_mails(mails: Sequence[GoldMail], probas: dict[int, Any], feats: dict[int, Feats],
                models: dict[int, NoiseModel], *, threshold: float | str | dict, smooth: float,
                sentence_split: bool, protect_chat: bool = True, rule_audit: bool = False) -> dict[str, float]:
    """EVAL_CONDITIONS のとおりに採点する。"""
    nan = float("nan")
    prof = PROFILES["training"]
    tp = n_del = n_y = body_fp = body_n = partial = flagged = 0
    sig_hit = sig_n = greet_hit = greet_n = 0
    for m in mails:
        model = models[m.idx]
        p = smooth_proba(probas[m.idx], model.trans, model.start, smooth)
        hc = feats[m.idx].col("header.address_continued")
        structural = structural_lines(m.lines, m.units)
        th = (threshold[m.idx] if isinstance(threshold, dict)
              else DecisionPolicy.from_dict(model.info.get("policy")) if threshold == "auto"
              else DecisionPolicy.from_dict(model.info.get("policy_label")) if threshold == "auto-label" else threshold)
        ds = decide_lines(m.lines, p, hc, profile=prof, threshold=th, sentence_split=sentence_split,
                          structural=structural, protect_chat=protect_chat, offline=True,
                          disabled_rules=model.info.get("disabled_rules", ()) if rule_audit else ())
        for k in range(min(m.limit, len(m.lines))):
            if subject_line(m.lines[k].nb):
                continue
            gold = m.labels[k]
            d = ds[k]
            dropped = not d.keep
            partial += int(d.partial)
            flagged += int(d.keep and d.flag)
            y = gold != "body"
            body = gold == "body"
            tp += int(dropped and y)
            n_del += int(dropped)
            n_y += int(y)
            body_fp += int(dropped and body)
            body_n += int(body)
            if gold == "signature":
                sig_n += 1
                sig_hit += int(dropped)
            if gold == "greeting":
                greet_n += 1
                greet_hit += int(dropped)
    nm = len(mails)
    return {"通": nm, "適合率": tp / n_del if n_del else nan, "再現率": tp / n_y if n_y else nan,
            "本文誤削除": body_fp, "本文誤削除/100通": 100 * body_fp / max(nm, 1), "本文行": body_n,
            "署名再現率": sig_hit / sig_n if sig_n else nan, "挨拶再現率": greet_hit / greet_n if greet_n else nan,
            "部分削除行": partial, "印の行": flagged}


def threshold_scores(m: GoldMail, p, feats: Feats, profile: dict, disabled: Sequence[str] = ()
                     ) -> list[tuple[float, str, bool]]:
    """しきい値で決まる行の (消す側の確率, 予測ラベル, 正解が消してよい行か)。規則・構造で決まる行は除く。"""
    p = valid_proba(p, len(m.lines))
    out = []
    for i in range(m.limit):
        if subject_line(m.lines[i].nb):
            continue
        out.append((float(1 - p[i, 0]), LABELS[int(p[i, 1:].argmax()) + 1], m.labels[i] != "body"))
    return out


def cross_calibrated(mails: Sequence[GoldMail], probas, feats, models, *, calibration, n_calib, smooth, seed,
                     budget=BODY_FP_BUDGET, flag_budget=FLAG_BUDGET):
    """Score each target with a policy derived exclusively from the independent calibration partition."""
    import random

    if (not calibration or any(m.split != "calibration" for m in calibration)
            or {m.idx for m in calibration}.intersection(m.idx for m in mails)):
        raise ValueError("independent calibration partition required")
    partitions = provenance(calibration)
    targets = provenance(mails)
    if any(set(partitions[k]).intersection(targets[k]) for k in partitions):
        raise ValueError("calibration overlaps scored rows")
    sample = random.Random(seed).sample(list(calibration), min(n_calib, len(calibration)))
    rows = [r for m in sample for r in threshold_scores(
        m, smooth_proba(probas[m.idx], models[m.idx].trans, models[m.idx].start, smooth), feats[m.idx],
        PROFILES["training"])]
    policy = na.calibrate_scores([s for s, _, _ in rows], [label for _, label, _ in rows],
                                 [y for _, _, y in rows], len(sample), budget=budget,
                                 flag_budget=flag_budget, conformal=True)
    return {m.idx: policy for m in mails}


def _log(msg: str) -> None:
    print(msg, flush=True)


def _make_embedder(args: argparse.Namespace) -> LineEmbedder | None:
    if not getattr(args, "embed_model", ""):
        return None
    cache = Path(args.emb_cache) if getattr(args, "emb_cache", "") else None
    return LineEmbedder(Path(args.embed_model), cache_path=cache)


def cmd_evaluate(args: argparse.Namespace) -> None:
    from sklearn.model_selection import GroupKFold

    if "batch" in args.stats or args.calib_mails:
        raise ValueError("batch statistics and calibration on evaluation rows are disabled")
    if args.out and not args.overwrite:
        o = Path(args.out)
        for p in (o, o.with_name(o.stem + "_seeds.csv")):
            if p.exists():
                raise SystemExit(f"[中止] 出力が既にあります: {p}（上書きするなら --overwrite）")
    if args.seq:
        importlib.import_module("torch")  # 事前の依存確認
    t0 = time.time()
    print(EVAL_CONDITIONS)
    gold = load_gold(Path(args.gold_dir))
    train = [m for m in gold if m.split == "train"]
    holdout = [m for m in gold if m.split == "dev"]
    gold = train + holdout
    dev_groups = [_group(m, args.group) for m in train]
    n_splits = min(args.folds, len(set(dev_groups)))
    if n_splits < 2:
        raise SystemExit(f"[中止] 分割の単位（{args.group}）の種類が 2 未満で、交差検証ができません")
    folds = list(GroupKFold(n_splits=n_splits).split(list(range(len(train))), groups=dev_groups))
    # train 内 OOF と、train 全体で学習したモデルによる独立 dev 評価。
    parts = [("train_oof", [train[i] for i in tr], [train[i] for i in va]) for tr, va in folds]
    if holdout:
        parts.append(("dev", train, holdout))
    group_of = lambda m: _group(m, args.group)  # noqa: E731
    _log(f"ゴールド {len(gold)} 通（train {len(train)}・holdout {len(holdout)}）。分割の単位: {args.group}・{args.folds} 分割・"
         f"並列 {args.jobs}")

    # 重ねる確率の列は、ラベルだけに依存する（行頻度・シードに依存しない）ので、分割ごとに 1 回だけ作る
    ng_cache = []
    for _, tr, tg in parts:
        tr_ng, tg_ng, _ = ngram_features(tr, tg, [group_of(m) for m in tr])
        ng_cache.append((tr_ng, tg_ng))
        _log(f"  n-gram の準備（分割 {len(ng_cache)}/{len(parts)}）: 累計 {time.time() - t0:.0f} 秒")
    embedder = _make_embedder(args)
    emb_cache = []
    if embedder is not None:
        embedder.encode([ln.text for m in gold for ln in m.lines])
        embedder.save_cache()
        _log(f"  埋め込み: {len(embedder.mem)} 種類の行・累計 {time.time() - t0:.0f} 秒")
        for _, tr, tg in parts:
            tr_e, tg_e, _ = stack_features(tr, tg, [group_of(m) for m in tr], lambda: EmbedMLP(embedder))
            emb_cache.append((tr_e, tg_e))
            _log(f"  埋め込みの MLP（分割 {len(emb_cache)}/{len(parts)}）: 累計 {time.time() - t0:.0f} 秒")

    feat_cache: dict[tuple, dict] = {}
    variants = ([("改良前", 0.0, False)] + [(f"平滑化{w}", w, False) for w in args.smooth]
                + [("文単位", 0.0, True)] + [(f"平滑化{w}+文単位", w, True) for w in args.smooth])
    seq_variants = [("系列(BiGRU)", 0.0, False), ("系列(BiGRU)+文単位", 0.0, True)]
    protects = {"on": [True], "off": [False], "both": [True, False]}[args.protect]
    stacks = ([("HGB", False, False)] + ([("HGB+埋め込み", True, False)] if embedder is not None else [])
              + ([("HGB+構成比", False, True)] if args.mail_share else []))
    crf_variants = [("CRF平均", 0.0, False)]
    work_dir = Path(args.out).resolve().parent if args.out else Path.cwd()
    mail_cache: dict[tuple, tuple] = {}
    thresholds = [*args.threshold, "auto", "auto-label"]
    audits = [False, True] if args.rule_audit else [False]
    rows = []
    for seed in range(args.seeds):
        for stats_mode in args.stats:
            for fs in args.feature_sets:
                for kind in args.models:
                    for comp, use_emb, use_mail in stacks:
                        probas: dict[str, dict[int, Any]] = {"train_oof": {}, "dev": {}}
                        probas_seq: dict[str, dict[int, Any]] = {"train_oof": {}, "dev": {}}
                        probas_crf: dict[str, dict[int, Any]] = {"train_oof": {}, "dev": {}}
                        models: dict[str, dict[int, NoiseModel]] = {"train_oof": {}, "dev": {}}
                        models_crf: dict[str, dict[int, NoiseModel]] = {"train_oof": {}, "dev": {}}
                        do_crf = args.crf and kind == "hgb" and args.rounds is None
                        feats_all: dict[str, dict[int, Feats]] = {"train_oof": {}, "dev": {}}
                        do_seq = args.seq and kind == "hgb"
                        for p_i, (name, tr, tg) in enumerate(parts):
                            st, sid = LineStats.build((m.text, m.sender) for m in tr), f"unseen{p_i}"
                            fc = feat_cache.setdefault((sid, fs), {})
                            fc.update(_feats_for([m for m in tr if m.idx not in fc], st, fs, jobs=args.jobs))
                            # unseen の評価側は、学習側の行頻度に、そのメール自身の分だけを足す（run と同じく「自分を含む」）
                            fc.update(_feats_for([m for m in tg if m.idx not in fc], st, fs,
                                                 add_self=stats_mode == "unseen", jobs=args.jobs))
                            tr_ng, tg_ng = ng_cache[p_i]
                            st_tr, st_tg = {"ng": tr_ng}, {"ng": tg_ng}
                            if use_emb:
                                st_tr["emb"], st_tg["emb"] = emb_cache[p_i]
                            if use_mail:
                                key = (sid, fs, p_i)
                                if key not in mail_cache:
                                    mail_cache[key] = mail_share_features(tr, tg, [group_of(m) for m in tr], fc,
                                                                          tr_ng, tg_ng)[:2]
                                st_tr["mail"], st_tg["mail"] = mail_cache[key]
                            t1 = time.time()
                            # 木の数は、分割ごとに、その学習側の中で、評価と同じ単位で取り分けた検証で、打ち切りにより決める
                            model = fit_on(tr, fc, st_tr, kind=kind, seed=seed, feature_set=fs,
                                           rounds=args.rounds, group_of=group_of, tune=args.tune,
                                           tune_time=args.tune_time)
                            if args.rule_audit:
                                model.info["rule_audit"], model.info["disabled_rules"] = audit_mail_rules(
                                    tr, fc, PROFILES["training"])
                            for m in tg:
                                probas[name][m.idx] = model.booster_proba(fc[m.idx], _stacked_for(st_tg, m.idx))
                                models[name][m.idx] = model
                                feats_all[name][m.idx] = fc[m.idx]
                            msg = f"木 {model.info['rounds']} 本"
                            if do_crf:
                                cm = attach_crf(model, tr, fc, work_dir=work_dir, weight=args.crf_weight,
                                                group_of=group_of)
                                for m in tg:
                                    probas_crf[name][m.idx] = cm.blend(probas[name][m.idx], fc[m.idx])
                                    models_crf[name][m.idx] = cm
                                msg += "・CRF"
                            if do_seq:
                                oof = oof_booster(tr, fc, st_tr, kind=kind, seed=seed, feature_set=fs,
                                                  rounds=model.info["rounds"], group_of=group_of)
                                w = fit_seq(tr, oof, fc, seed=seed, group_of=group_of)
                                for m in tg:
                                    probas_seq[name][m.idx] = seq_predict(w, probas[name][m.idx], fc[m.idx])
                                msg += f"・BiGRU {int(w['epochs'])} エポック"
                            _log(f"    {stats_mode}・{fs}・{kind}・{comp}・分割 {p_i + 1}/{len(parts)}: {msg}・"
                                 f"{time.time() - t1:.0f} 秒（累計 {time.time() - t0:.0f} 秒）")
                        sources = ([(probas, variants, models)] + ([(probas_seq, seq_variants, models)] if do_seq else [])
                                   + ([(probas_crf, crf_variants, models_crf)] if do_crf else []))
                        for part, mails in (("train_oof", train), ("dev", holdout)):
                            if not mails:
                                continue
                            for src, vs, mdl in sources:
                                for vname, w_s, ss in vs:
                                    for pc in protects:
                                        for ra in audits:
                                            for th in thresholds:
                                                th_name = th
                                                r = score_mails(mails, src[part], feats_all[part], mdl[part],
                                                                threshold=th, smooth=w_s, sentence_split=ss,
                                                                protect_chat=pc, rule_audit=ra)
                                                rows.append({"part": part, "行頻度": stats_mode, "特徴量": fs,
                                                             "モデル": kind, "構成": comp, "変更": vname,
                                                             "会話文の保護": "あり" if pc else "なし",
                                                             "規則の点検": "あり" if ra else "なし", "しきい値": th_name,
                                                             "seed": seed, **r})
                        _log(f"  seed {seed}・{stats_mode}・{fs}・{kind}・{comp}: {time.time() - t0:.0f} 秒")

    import pandas as pd

    df = pd.DataFrame(rows)
    keys = ["part", "行頻度", "特徴量", "モデル", "構成", "変更", "会話文の保護", "規則の点検", "しきい値"]
    agg = df.groupby(keys, sort=False).agg(
        適合率=("適合率", "mean"), 再現率=("再現率", "mean"), 再現率sd=("再現率", "std"),
        本文誤削除=("本文誤削除", "mean"), 本文誤削除per100=("本文誤削除/100通", "mean"),
        署名再現率=("署名再現率", "mean"), 挨拶再現率=("挨拶再現率", "mean"),
        部分削除行=("部分削除行", "mean"), 印の行=("印の行", "mean")).reset_index()
    with pd.option_context("display.width", 240, "display.max_rows", 1000, "display.float_format", "{:.4f}".format):
        print(f"\n{args.seeds} シード平均（構成の比較は、本文誤削除が同じくらいになるしきい値どうしで行う）\n")
        print(agg.to_string(index=False))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        agg.to_csv(out, index=False, encoding="utf-8-sig")
        df.to_csv(out.with_name(out.stem + "_seeds.csv"), index=False, encoding="utf-8-sig")
        print(f"\n書き出し: {out}")
    print(f"所要 {time.time() - t0:.0f} 秒")


POLICY_VERSION = "mail-noise-policy-v2"


def load_policy_file(path: Path, model: NoiseModel | None) -> dict:
    """calibrate の方針ファイル。別のモデルのために作ったものは使わない（モデルの meta.json の識別値で照合）。"""
    if model is None:
        raise SystemExit("[中止] --policy は --model と一緒に指定してください")
    d = json.loads(path.read_text(encoding="utf-8"))
    if d.get("version") != POLICY_VERSION:
        raise SystemExit(f"[中止] 方針ファイルの版が違います: {d.get('version')}")
    if d.get("model_meta_sha256") != model.meta_digest:
        raise SystemExit("[中止] 方針ファイルは、別のモデルのために作られています（meta.json の識別値が違う）")
    if (d.get("split") != "calibration" or d.get("mode") not in {"global", "label"}
            or d.get("smooth") != model.info.get("smooth", 0.0)
            or d.get("profile") not in PROFILES or type(d.get("n_mails")) is not int or d["n_mails"] <= 0
            or not isinstance(d.get("disabled_rules"), list)
            or not all(isinstance(r, str) for r in d["disabled_rules"])
            or not isinstance(d.get("rule_audit"), dict)):
        raise ValueError("invalid independent calibration metadata")
    for name in ("budget", "flag_budget"):
        value = d.get(name)
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid calibration budget")
    if (not isinstance(d.get("policy"), dict) or
            (not d["policy"].get("remove_at_by_label") and d["policy"].get("remove_at") != nd.NO_REMOVE)):
        raise ValueError("calibrated label thresholds required")
    global_policy = DecisionPolicy.from_dict(d["policy"])
    if d["mode"] == "label" and not isinstance(d.get("policy_label"), dict):
        raise ValueError("label policy required")
    if d.get("policy_label") is not None:
        local = DecisionPolicy.from_dict(d["policy_label"])
        if not local.remove_at_by_label and local.remove_at != nd.NO_REMOVE:
            raise ValueError("calibrated label thresholds required")
        if any(local.threshold(lab) < global_policy.threshold(lab) for lab in REMOVE):
            raise ValueError("label override bypasses calibration")
    return d


def provenance(mails):
    def digest(text):
        return hashlib.sha256(" ".join(nfkc(text).casefold().split()).encode()).hexdigest()
    return {"texts": sorted({digest(m.text) for m in mails}),
            "senders": sorted({digest(alias) for m in mails for alias in (m.sender, *m.sender_aliases) if alias.strip()})}


def cmd_calibrate(args: argparse.Namespace) -> None:
    """対象データ（正解付き。gold_sample.parquet と gold_labels.json の形）で、しきい値と強制規則を決め直す。
    モデルは学習し直さない。しきい値は分割コンフォーマル方式で決める。適用条件と独立評価を要する。"""
    out = Path(args.out)
    if out.exists() and not args.overwrite:
        raise SystemExit(f"[中止] 出力が既にあります: {out}（上書きするなら --overwrite）")
    model = NoiseModel.load(Path(args.model), Path(args.model_sums))
    profile = PROFILES[args.profile]
    gold = [m for m in load_gold(Path(args.gold_dir)) if m.split == "calibration"]
    prior = model.info.get("training_provenance")
    if not gold or not prior or not prior.get("texts"):
        raise ValueError("independent calibration rows and training provenance required")
    if any(set(values).intersection(prior[key]) for key, values in provenance(gold).items()):
        raise ValueError("calibration overlaps training data")
    feats = _feats_for(gold, LineStats.build([]), model.feature_set, add_self=True, jobs=args.jobs)
    audit, disabled = audit_mail_rules(gold, feats, profile, min_precision=args.rule_precision)
    smooth = float(model.info.get("smooth", 0.0))
    probabilities = {m.idx: model.predict(feats[m.idx], [ln.text for ln in m.lines], smooth=smooth) for m in gold}
    rows = [r for m in gold for r in threshold_scores(m, probabilities[m.idx], feats[m.idx], profile, disabled)]
    scores, labels, noise = [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows]
    n = len(gold)
    pol = na.calibrate_scores(scores, labels, noise, n, budget=args.budget, flag_budget=args.flag_budget, conformal=True)
    pol_label = (na.calibrate_scores(scores, labels, noise, n, budget=args.budget, flag_budget=args.flag_budget,
                                     per_label=True) if n >= args.min_mails_per_label else None)
    if pol_label is not None:
        bounds = {lab: max(pol.threshold(lab), pol_label.threshold(lab)) for lab in REMOVE}
        pol_label = DecisionPolicy(max(pol.remove_at, pol_label.remove_at), pol_label.flag_at, bounds)
    selected = pol_label if args.label_thresholds and pol_label else pol
    removed = []
    for m in gold:
        decisions = decide_lines(m.lines, probabilities[m.idx], feats[m.idx].col("header.address_continued"),
                                 profile=profile, threshold=selected, structural=structural_lines(m.lines, m.units),
                                 disabled_rules=disabled, offline=True)
        removed.extend((not decisions[i].keep, m.labels[i] != "body") for i in range(m.limit)
                       if not subject_line(m.lines[i].nb))
    body_fp = sum(1 for dropped, y in removed if dropped and not y)
    recall = sum(1 for dropped, y in removed if dropped and y) / max(sum(noise), 1)
    d = {"version": POLICY_VERSION, "split": "calibration", "smooth": smooth, "model_meta_sha256": model.meta_digest, "created": datetime.now().isoformat(
        timespec="seconds"), "n_mails": n, "budget": args.budget, "flag_budget": args.flag_budget,
         "profile": args.profile, "mode": "label" if pol_label and args.label_thresholds else "global",
         "policy": pol.to_dict(), "policy_label": pol_label.to_dict() if pol_label else None,
         "rule_audit": audit, "disabled_rules": disabled,
         "fit_on_calibration_data": {"recall": round(recall, 4), "body_fp_per100": round(100 * body_fp / max(n, 1), 2)}}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: d[k] for k in ("n_mails", "policy", "disabled_rules", "fit_on_calibration_data")},
                     ensure_ascii=False))
    print(f"書き出し: {out}（run の --policy で使う）")


def cmd_train(args: argparse.Namespace) -> None:
    out = Path(args.out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())) and not args.overwrite:
        raise SystemExit(f"[中止] 出力フォルダが空ではありません: {out}（上書きするなら --overwrite）")
    if args.seq:
        importlib.import_module("torch")
    if args.crf and importlib.util.find_spec("pycrfsuite") is None:
        raise SystemExit("[中止] CRF には python-crfsuite が要ります（pip install python-crfsuite。使わないなら --no-crf）")
    t0 = time.time()
    gold = load_gold(Path(args.gold_dir))
    mails = [m for m in gold if m.split == "train"]
    if not mails or args.seq and args.crf:
        raise ValueError("train rows required; choose at most one sequence component")
    group_of = lambda m: _group(m, args.group)  # noqa: E731
    groups = [group_of(m) for m in mails]
    tr_ng, _, full_ng = ngram_features(mails, [], groups)
    stacked: dict[str, dict[int, Any]] = {"ng": tr_ng}
    _log(f"n-gram: {time.time() - t0:.0f} 秒")
    embedder = _make_embedder(args)
    emb_head = None
    if embedder is not None:
        tr_e, _, emb_head = stack_features(mails, [], groups, lambda: EmbedMLP(embedder, seed=args.seed))
        stacked["emb"] = tr_e
        embedder.save_cache()
        _log(f"埋め込みの MLP: {time.time() - t0:.0f} 秒")
    # 行頻度も、学習に使うメールだけから作る（--dev-only のとき、test のメールが行頻度に入ると、後で test で測る値に漏れる）
    stats = LineStats.build((m.text, m.sender) for m in mails)
    feats = _feats_for(mails, stats, args.feature_set, jobs=args.jobs)
    _log(f"特徴量: {time.time() - t0:.0f} 秒")
    mail_full = None
    if args.mail_share:
        stacked["mail"], _, mail_full = mail_share_features(mails, [], groups, feats, tr_ng, {})
    model = fit_on(mails, feats, stacked, kind="hgb", seed=args.seed, feature_set=args.feature_set,
                   ngram=full_ng, rounds=args.rounds, group_of=group_of, tune=args.tune, tune_time=args.tune_time)
    audit, disabled = audit_mail_rules(mails, feats, PROFILES["training"])
    model.info["training_provenance"] = provenance(mails)
    model.info["policy_source"] = "train_oof_diagnostic"
    model.info["rule_audit"] = audit
    model.info["disabled_rules"] = disabled if args.rule_audit else []
    model.emb = emb_head
    model.mail = mail_full
    _log(f"HGB（木 {model.info['rounds']} 本）: {time.time() - t0:.0f} 秒")
    if args.crf and not model.cv:
        _log("CRF: --rounds を指定したため付けない（交差検証の確率が無い）")
    elif args.crf:
        out.mkdir(parents=True, exist_ok=True)
        model = attach_crf(model, mails, feats, work_dir=out, weight=args.crf_weight, group_of=group_of)
        _log(f"CRF（重み {model.crf_weight}）: {time.time() - t0:.0f} 秒")
    model.info["policy_mode"] = "label" if args.label_thresholds else "global"
    if args.seq:
        oof = oof_booster(mails, feats, stacked, kind="hgb", seed=args.seed, feature_set=args.feature_set,
                          rounds=model.info["rounds"], group_of=group_of)
        model.seq = fit_seq(mails, oof, feats, seed=args.seed, group_of=group_of, log=_log)
        _log(f"BiGRU: {time.time() - t0:.0f} 秒")
    if args.threshold is not None:
        pol = DecisionPolicy.from_dict(model.info.get("policy"))
        model.info["policy"] = DecisionPolicy(max(args.threshold, pol.remove_at), pol.flag_at, pol.remove_at_by_label).to_dict()
    model.info["threshold"] = DecisionPolicy.from_dict(model.info.get("policy")).remove_at
    model.info.update({
        "trained_on": f"{len(mails)} 通（{Path(args.gold_dir).name}）",
        "smooth": args.smooth, "created": datetime.now().isoformat(timespec="seconds"),
        "sudachi_version": "",
        "embed": ({"name": embedder.model_dir.name, "digest": embedder.digest, "prefix": embedder.prefix,
                   "max_chars": EMB_MAX_CHARS} if embedder is not None else None),
        "seq": bool(args.seq), "libs": _lib_versions(), "train_seconds": round(time.time() - t0)})
    model.save(out)
    print(f"書き出し: {out}（{'・'.join(model.files)}・SHA256SUMS）")
    print("SHA256SUMS は、モデルのフォルダの外の、信頼できる場所に複写して保管し、run の --model-sums で指定してください"
          "（フォルダの中の一覧は、差し替えを防げないので run では受け付けません）")
    if embedder is not None:
        print(f"run では、同じ埋め込みモデルのフォルダを --embed-model で指定してください: {embedder.model_dir}")


# =============================================================================
# 9. 取り込み（eml・CSV・Excel）
# =============================================================================
@dataclass
class RawMail:
    key: str
    source: str
    meta: Meta
    body: str
    origin: str          # eml / columns
    origin_id: str = ""  # 内容に基づく出所の識別子（eml のバイト列のハッシュ / 表のハッシュ＋行・ID 列）。ファイル名だけにしない


_RE_JA_COMMON = re.compile(r"[\t\n\r\x20-\x7eぁ-んァ-ヶー一-龥々　-〿！-～]")


def _ja_score(text: str) -> float:
    """日本語の文書らしさ（よく使う文字の割合）。文字コードを取り違えると、半角カナや記号が増えて下がる。"""
    return len(_RE_JA_COMMON.findall(text)) / max(len(text), 1)


def _try_decode(data: bytes, codecs: Iterable[str]) -> str | None:
    for c in codecs:
        try:
            return data.decode(c)
        except (LookupError, UnicodeDecodeError):
            continue
    return None


def _decode_bytes(data: bytes, charset: str | None) -> str:
    """バイト列を文字列にする。指定の文字コードで読めなければ、次の順で推定する:
    ESC の印がある → ISO-2022-JP（拡張を含む）。ASCII のバイトだけで書かれるので、utf-8 としても「読めてしまう」ため先に試す
    → utf-8（厳密に。他の日本語の文字コードのバイト列では、ほぼ必ず失敗する）
    → cp932 と EUC-JP の両方で読み、日本語らしさの高い方（cp932 を先に試すと、EUC-JP が「読めてしまい」化ける）。"""
    cs = (charset or "").lower()
    if cs in ("shift_jis", "shift-jis", "sjis", "x-sjis"):
        cs = "cp932"
    if cs in ("unknown-8bit", "x-unknown", "us-ascii", "ascii"):
        cs = ""                     # 指定が無いのと同じ（生の 8 ビットのヘッダ・ASCII と偽った本文）
    if cs:
        codecs = [cs, "iso2022_jp_ext"] if cs.startswith("iso-2022-jp") else [cs]
        if (text := _try_decode(data, codecs)) is not None:
            return text
    if b"\x1b" in data and (text := _try_decode(data, ("iso-2022-jp", "iso2022_jp_ext"))) is not None:
        return text
    if (text := _try_decode(data, ("utf-8",))) is not None:
        return text
    cands = [t for t in (_try_decode(data, (c,)) for c in ("cp932", "euc_jp")) if t is not None]
    if cands:
        return max(cands, key=_ja_score)
    return data.decode("utf-8", errors="replace")


def _decode_header_value(value: Any) -> str:
    """ヘッダの値を文字列にする。生の 8 ビット（cp932 等をそのまま書いたヘッダ）は、Header オブジェクトのまま
    decode_header に渡すと、unknown-8bit のバイト列として取り出せる（str にすると、置換文字に化けて戻せない）。"""
    if value is None:
        return ""
    out = []
    for frag, cs in decode_header(value if not isinstance(value, str) else value):
        out.append(_decode_bytes(frag, cs) if isinstance(frag, bytes) else frag)
    return re.sub(r"\s+", " ", "".join(out)).strip()


class _HtmlText(HTMLParser):
    """HTML の本文を行のテキストにする。blockquote の中は、深さぶん「> 」を付ける（引用の深さを保つ）。"""
    BLOCK = {"p", "div", "tr", "li", "table", "pre", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.buf: list[str] = []
        self.depth = 0
        self.skip = 0

    def newline(self) -> None:
        text = "".join(self.buf).strip()
        self.buf = []
        self.lines.append(("> " * self.depth + text) if text else "")

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in ("script", "style", "head"):
            self.skip += 1
        elif tag == "br":
            self.newline()
        elif tag == "blockquote":
            self.newline()
            self.depth += 1
        elif tag in self.BLOCK:
            self.newline()

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag == "blockquote":
            self.newline()
            self.depth = max(0, self.depth - 1)
        elif tag in self.BLOCK:
            self.newline()

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.buf.append(re.sub(r"\s+", " ", data))


def html_to_text(markup: str) -> str:
    p = _HtmlText()
    p.feed(markup)
    p.close()
    p.newline()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(p.lines)).strip()


def _env_int(name: str, default: int) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    try:
        value = int(raw or default)
    except ValueError:
        value = 0
    if value <= 0:
        import warnings

        warnings.warn(f"{name}={raw!r} is not a positive integer; using default {default}", RuntimeWarning, stacklevel=2)
        return default
    return value


def max_mime_parts() -> int:
    """MAIL_MAX_MIME_PARTS（既定 200）: 1 通の MIME パートの数の上限。超えたら読まない。"""
    return _env_int("MAIL_MAX_MIME_PARTS", 200)


def max_mime_depth() -> int:
    """MAIL_MAX_MIME_DEPTH（既定 20）: MIME の入れ子の深さの上限。超えたら読まない。"""
    return _env_int("MAIL_MAX_MIME_DEPTH", 20)


def read_eml(path: Path) -> RawMail:
    data_all = path.read_bytes()
    msg = BytesParser(policy=policy.compat32).parsebytes(data_all)

    def hdr(name: str) -> str:
        return " ".join(_decode_header_value(v) for v in msg.get_all(name, []))

    meta = Meta(origin="eml")
    addrs = parse_addresses(hdr("From"))
    meta.sender = addrs[0] if addrs else Address()
    meta.to, meta.cc, meta.bcc = (parse_addresses(hdr(n)) for n in ("To", "Cc", "Bcc"))
    meta.date_raw = hdr("Date")
    meta.date_iso, meta.date_conf = parse_date(meta.date_raw)
    meta.subject = hdr("Subject")
    meta.message_id = hdr("Message-ID").strip("<> ")
    meta.in_reply_to = hdr("In-Reply-To").strip("<> ")
    meta.references = [r.strip("<>") for r in hdr("References").split() if r.strip("<>")]

    plain: list[str] = []
    markup: list[str] = []

    part_cap, depth_cap = max_mime_parts(), max_mime_depth()
    # 再帰しない（深い入れ子でスタックを使い切らない）。順序は深さ優先・左から（従来どおり）
    stack: list[tuple[Any, int]] = [(msg, 0)]
    n_parts = 0
    while stack:
        part, depth = stack.pop()
        n_parts += 1
        if n_parts > part_cap:
            raise ValueError(f"mime_part_limit（上限 {part_cap}）")
        if depth > depth_cap:
            raise ValueError(f"mime_depth_limit（上限 {depth_cap}）")
        ctype = part.get_content_type()
        if ctype == "message/rfc822":
            inner = part.get_payload()
            subj = _decode_header_value(inner[0].get("Subject")) if isinstance(inner, list) and inner else ""
            meta.attachments.append(f"(添付メール) {subj}".strip())
            continue
        if part.is_multipart():
            subs = part.get_payload()
            if isinstance(subs, list):
                if n_parts + len(stack) + len(subs) > part_cap:
                    raise ValueError(f"mime_part_limit（上限 {part_cap}）")
                stack.extend((sub, depth + 1) for sub in reversed(subs))
            continue
        filename = _decode_header_value(part.get_filename()) if part.get_filename() else ""
        disp = (part.get("Content-Disposition") or "").lower()
        if filename or disp.startswith("attachment"):
            meta.attachments.append(filename or "(名前なし)")
            continue
        data = part.get_payload(decode=True) or b""
        if ctype == "text/plain":
            plain.append(_decode_bytes(data, part.get_content_charset()))
        elif ctype == "text/html":
            markup.append(_decode_bytes(data, part.get_content_charset()))

    body = "\n".join(plain) if plain else html_to_text("\n".join(markup))
    return RawMail(key=path.stem, source=str(path), meta=meta, body=body, origin="eml",
                   origin_id="eml-sha256:" + hashlib.sha256(data_all).hexdigest()[:16])


COLUMN_ALIASES = {
    "id": ("id", "doc_id", "docid", "文書id", "mail_id", "controlnumber", "control number", "begdoc", "番号"),
    "text": ("text", "本文", "body", "original_text", "message", "内容"),
    "from": ("from", "差出人", "送信者", "sender", "sender_email", "from_email", "差出人アドレス"),
    "from_name": ("sender_name", "差出人名", "from_name", "送信者名"),
    "to": ("to", "宛先", "受信者"),
    "cc": ("cc",),
    "bcc": ("bcc",),
    "date": ("date", "送信日時", "日付", "sent", "sentdate", "date sent", "datesent", "送信日", "受信日時"),
    "subject": ("subject", "件名", "title", "題名"),
    "message_id": ("message-id", "message_id", "messageid"),
    "in_reply_to": ("in-reply-to", "in_reply_to", "inreplyto"),
    "references": ("references",),
}


def _chatbot_root() -> None:
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)


def _read_csv(path: Path) -> list[list[str]]:
    try:
        _chatbot_root()
        from rag_core.document_converters.csv_converter import read_csv_rows
    except ImportError:
        read_csv_rows = None
    if read_csv_rows is not None:
        return read_csv_rows(path)[0]
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp932", "euc_jp"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise SystemExit(f"[中止] 文字コードを判定できません: {path}")
    delim = "\t" if path.suffix.lower() == ".tsv" else ","
    return list(csv.reader(text.splitlines(), delimiter=delim))


def _read_xlsx(path: Path, sheet: str) -> list[list[str]]:
    try:
        _chatbot_root()
        from rag_core.document_converters import xlsx_converter as X
        from rag_core.document_converters.limits import open_office_zip
    except ImportError:
        X = None
    if X is None:
        import openpyxl

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb[sheet] if sheet else wb.worksheets[0]
        return [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
    with open_office_zip(path) as zf:
        shared, formats, d1904 = X._shared_strings(zf), X._cell_formats(zf), X._uses_1904_dates(zf)
        chosen = [t for t in X._sheet_targets(zf) if not sheet or t[0] == sheet]
        if not chosen:
            raise SystemExit(f"[中止] シートがありません: {sheet}")
        rows = X._sheet_rows(zf, chosen[0][1], shared, formats, d1904)
    width = max((max(r) for r in rows.values() if r), default=-1) + 1
    return [[rows[r].get(c, "") for c in range(width)] for r in sorted(rows)]


def read_table(path: Path, overrides: dict[str, str], sheet: str = "") -> list[RawMail]:
    rows = _read_xlsx(path, sheet) if path.suffix.lower() in (".xlsx", ".xlsm") else _read_csv(path)
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    if not rows:
        return []
    header = [nfkc(str(h)).strip().lower() for h in rows[0]]
    cols: dict[str, int] = {}
    for fname, aliases in COLUMN_ALIASES.items():
        want = [nfkc(overrides[fname]).strip().lower()] if fname in overrides else list(aliases)
        for a in want:
            if a in header:
                cols[fname] = header.index(a)
                break
        if fname in overrides and fname not in cols:
            raise SystemExit(f"[中止] 列が見つかりません: {overrides[fname]}（{path.name} の列: {rows[0]}）")
    if "text" not in cols:
        raise SystemExit(f"[中止] 本文の列が見つかりません（--col text=<列名> で指定）。列: {rows[0]}")
    out: list[RawMail] = []
    for r_i, row in enumerate(rows[1:], 2):
        def get(name: str, row: list = row) -> str:
            j = cols.get(name)
            return str(row[j]).strip() if j is not None and j < len(row) and row[j] is not None else ""

        meta = Meta(origin="columns")
        if get("from"):
            _apply_field(meta, "from", get("from"))
        if get("from_name") and not meta.sender.name:
            meta.sender.name = get("from_name")
        for fname in ("to", "cc", "bcc", "date", "subject"):
            if get(fname):
                _apply_field(meta, fname, get(fname))
        meta.message_id = get("message_id").strip("<> ")
        meta.in_reply_to = get("in_reply_to").strip("<> ")
        meta.references = [x.strip("<>") for x in get("references").split() if x.strip("<>")]
        key = get("id") or f"{path.stem}#{r_i}"
        # 出所の識別子: ファイル名だけでは別の同名ファイルと衝突する。十分長い ID 列はそのまま（並べ替えに強い）、
        # 短い ID 列はファイルの内容のハッシュと組にする。ID 列が無ければ、内容のハッシュ＋行番号
        row_id = get("id")
        if len(row_id) >= 8:
            origin_id = "table-id:" + row_id
        elif row_id:
            origin_id = f"table-sha256:{file_hash}:id:{row_id}"
        else:
            origin_id = f"table-sha256:{file_hash}:row{r_i}"
        out.append(RawMail(key=key, source=f"{path.name}:{r_i}", meta=meta, body=get("text"), origin="columns",
                           origin_id=origin_id))
    return out


MAX_EML_BYTES = 50 * 1024 * 1024     # これより大きい eml は読まない（添付の巨大なメールでメモリを使い切らない）


def _error_row(source: str, stage: str, e: BaseException, key: str = "") -> dict:
    return {"key": key, "source": source, "stage": stage, "error": type(e).__name__, "message": str(e)[:300]}


def read_eml_dir(files: Sequence[Path], failures: list[dict]) -> list[RawMail]:
    """eml を 1 通ずつ読む。壊れた・大きすぎる eml は、failures に記録して飛ばす（全体は止めない）。"""
    out = []
    for p in files:
        try:
            size = p.stat().st_size
            if size > MAX_EML_BYTES:
                raise ValueError(f"{size} バイト（上限 {MAX_EML_BYTES}）")
            out.append(read_eml(p))
        except Exception as e:
            failures.append(_error_row(str(p), "read", e, p.stem))
    return out


def iter_inputs(path: Path, overrides: dict[str, str], sheet: str = "",
                failures: list[dict] | None = None) -> list[RawMail]:
    failures = [] if failures is None else failures
    if path.is_dir():
        files = sorted(p for p in path.rglob("*") if p.suffix.lower() == ".eml")
        if not files:
            raise SystemExit(f"[中止] フォルダに .eml がありません: {path}（msg は eml に変換してから入れてください）")
        return read_eml_dir(files, failures)
    suf = path.suffix.lower()
    if suf == ".eml":
        return read_eml_dir([path], failures)
    if suf in (".csv", ".tsv", ".xlsx", ".xlsm"):
        return read_table(path, overrides, sheet)
    if suf == ".msg":
        raise SystemExit("[中止] msg は読みません。eml に変換してから入れてください")
    raise SystemExit(f"[中止] 読めない形式です: {path}（eml のフォルダ・.eml・.csv・.tsv・.xlsx・.xlsm）")


# =============================================================================
# 10. 処理の本体（構造化 → ノイズ除去 → 引用の照合 → スレッド化）
# =============================================================================
@dataclass
class Message:
    key: str
    source: str
    meta: Meta
    text: str
    context: str = ""
    restored: bool = False
    from_key: str = ""           # 復元したメールなら、どのメールの引用から作ったか
    parent: str = ""
    parent_basis: str = ""       # header（In-Reply-To）/ quote（引用の照合）/ quote_chain（引用の連なり）/ subject
    n_lines: int = 0
    n_removed: int = 0
    n_flagged: int = 0
    quoted_extra: str = ""       # 引用が手元のメールと重複したが、引用側にだけあった記述（duplicate_extra）
    status: str = "ok"           # ok / segment_failed（引用の分割に失敗。全体を 1 通として扱った）/
                                 # noise_failed（分類に失敗。何も消していない）/ noise_skipped（長すぎて分類しない）
    origin_id: str = ""          # RawMail.origin_id（原本の出所。復元したメールは空）
    participants: frozenset = frozenset()   # From/To/Cc（＋メールボックスの持ち主）の正規化アドレス。BCC は入れない
    quote_refs: list = field(default_factory=list)   # 引用を参照に置き換えた先（キー、または prior:<source_doc>）
    quoted_inline: list = field(default_factory=list)  # 照合できたが、参照に置き換えず本文に残した引用（(状態, 本文)）
    superseded_by: str = ""      # この通の内容を丸ごと引用し、参加者が同じかそれ以上の、後のメールのキー
    quotes_redundant: bool = False   # この通の引用部分が、superseded_by の通の引用に含まれる


_RE_REPLY_PREFIX = re.compile(r"^\s*((re|fw|fwd|返信|転送)\s*(\[\d+\])?\s*[:：]\s*)+", re.I)


def subject_norm(s: str) -> str:
    return re.sub(r"\s+", " ", _RE_REPLY_PREFIX.sub("", nfkc(s or "")).strip().lower())


def _shingles(text: str, k: int = 4) -> set[str]:
    t = fold_for_match(text)
    return {t[i:i + k] for i in range(len(t) - k + 1)} if len(t) >= k else set()


class ShingleIndex:
    """引用された本文が、手元のどのメールの本文と同じかを探す（文字 4-gram の重なり率）。"""

    def __init__(self) -> None:
        self.sets: dict[str, set[str]] = {}
        self.post: dict[str, list[str]] = defaultdict(list)

    def add(self, key: str, sh: set[str]) -> None:
        if len(sh) < 8:
            return
        self.sets[key] = sh
        for s in sh:
            self.post[s].append(key)

    def best(self, sh: set[str], exclude: set[str]) -> tuple[str, float, float]:
        """最も近いメールの (キー, 引用側の包含率, 候補側の包含率)。
        引用側の包含率 = 引用の 4-gram のうち、候補にもある割合（高ければ、引用の内容は候補で全部わかる）。
        候補側の包含率 = 候補の 4-gram のうち、引用にもある割合（高ければ、候補が引用に含まれている）。
        引用側を優先して選ぶ（情報を失わない重複を先に探す）。"""
        if len(sh) < 8:
            return "", 0.0, 0.0
        counts: Counter[str] = Counter()
        for s in sh:
            keys = self.post.get(s, ())
            if len(keys) > 2000:
                continue
            counts.update(keys)
        best: tuple[str, float, float] = ("", 0.0, 0.0)
        for key, c in counts.most_common(20):
            if key in exclude:
                continue
            cand = (key, c / len(sh), c / len(self.sets[key]))
            if (cand[1], cand[2]) > (best[1], best[2]):
                best = cand
        return best


MIN_QUOTE_COVER = 0.3      # 候補側の包含率で一致とみなすときの、引用側の包含率の下限
MIN_REF_SHINGLES = 20      # 候補側の包含率で一致とみなすときの、候補の 4-gram の数の下限（短いメールの偶然の一致を防ぐ）
MIN_EXTRA_CHARS = 6        # 引用にしか無い記述を「追記」として残す文字数の下限（記号・空白を除く）


def _extra_lines(text: str, ref_sh: set[str]) -> str:
    """引用の行のうち、照合先のメールにほとんど無い行（4-gram の半分以上が照合先に無い）だけを返す。"""
    out = []
    for line in text.split("\n"):
        sh = _shingles(line)
        if sh and len(sh - ref_sh) / len(sh) >= 0.5:      # 4 字未満の行（名前だけ等）は、判定できないので入れない
            out.append(line)
    return "\n".join(out)


def _merge_meta(base: Meta, extra: Meta | None) -> Meta:
    if extra is None:
        return base
    if base.empty():
        base.origin = extra.origin          # 項目が本文の先頭のヘッダからしか取れなかった
    if not base.sender.label():
        base.sender = extra.sender
    for name in ("to", "cc", "bcc", "attachments"):
        if not getattr(base, name):
            setattr(base, name, getattr(extra, name))
    if not base.date_raw:
        base.date_raw, base.date_iso, base.date_conf = extra.date_raw, extra.date_iso, extra.date_conf
    if not base.subject:
        base.subject = extra.subject
    return base


def _norm_addr(addr: str) -> str:
    # One normalization for participants and ACL digests (a mismatch would let
    # the reference-visibility check and the ACL disagree about who is who).
    from rag_core.mail_access import normalize_address

    return normalize_address(addr)


def participants_of(meta: Meta, extra: Iterable[str] = ()) -> frozenset:
    """アクセス権の判定に使う参加者（From/To/Cc の正規化アドレス＋ extra）。BCC は入れない。"""
    out = {_norm_addr(a.addr) for a in [meta.sender, *meta.to, *meta.cc]}
    out.update(_norm_addr(a) for a in extra)
    out.discard("")
    return frozenset(out)


SUPERSEDE_COVER = 0.9      # 後のメールの引用が、前のメールの内容をこの割合以上含むとき「丸ごと引用した」とみなす


class PriorIndex:
    """過去の取り込みのメール（ハッシュした 4-gram と参加者）。本文は持たない。

    各項目: {"source_doc", "participants_h": [...], "sh": [ハッシュ...（昇順・下位 k 個）], "n": 元の個数}。
    下位 k 個だけを持つとき、包含率は「k 個目の値以下」の範囲で推定する（bottom-k sketch）。"""

    def __init__(self, entries: Iterable[dict]) -> None:
        self.items: list[tuple[str, frozenset, frozenset, str]] = []
        self.post: dict[str, list[int]] = defaultdict(list)
        for e in entries or ():
            sh = [str(x) for x in (e.get("sh") or [])]
            doc = str(e.get("source_doc") or "")
            if len(sh) < 8 or not doc:
                continue
            tau = sh[-1] if int(e.get("n") or len(sh)) > len(sh) else ""
            i = len(self.items)
            self.items.append((doc, frozenset(str(x) for x in e.get("participants_h") or ()), frozenset(sh), tau))
            for h in sh:
                self.post[h].append(i)

    def best(self, hsh: set[str]) -> tuple[int, float, float, set[str]]:
        """(項目の番号, 引用側の包含率の推定, 候補側の包含率の推定, 比較した範囲の引用のハッシュ)。無ければ (-1, 0, 0, ∅)。"""
        counts: Counter[int] = Counter()
        for h in hsh:
            counts.update(self.post.get(h, ()))
        best: tuple[int, float, float, set[str]] = (-1, 0.0, 0.0, set())
        for i, _ in counts.most_common(20):
            doc, _parts, sh, tau = self.items[i]
            domain = {h for h in hsh if not tau or h <= tau}
            if len(domain) < 8:
                continue
            common = len(domain & sh)
            cand = (i, common / len(domain), common / len(sh), domain)
            if (cand[1], cand[2]) > (best[1], best[2]):
                best = cand
        return best


@dataclass
class RunResult:
    messages: list[Message]
    segments: list[dict]
    removed: list[dict]
    failures: list[dict] = field(default_factory=list)


def _run_features(todo: Sequence[tuple], stats: LineStats, feature_set: str, jobs: int,
                  failures: list[dict]) -> dict[str, Feats]:
    """run の特徴量（1 通ずつ失敗を隔離する。並列は fork できる OS だけ）。"""
    out: dict[str, Feats] = {}
    items = [(r.key, r.source, lines, units, meta.sender.key()) for r, lines, units, meta, _ in todo]
    if jobs > 1 and len(items) >= 64 and _can_fork():
        _POOL.update(items=items, stats=stats, fs=feature_set)
        try:
            with multiprocessing.get_context("fork").Pool(jobs) as pool:
                results = pool.map(_run_feat_worker, range(len(items)), chunksize=8)
        finally:
            _POOL.clear()
    else:
        _POOL.update(items=items, stats=stats, fs=feature_set)
        try:
            results = [_run_feat_worker(i) for i in range(len(items))]
        finally:
            _POOL.clear()
    for key, source, feats, err in results:
        if err is not None:
            failures.append({"key": key, "source": source, "stage": "features", "error": err[0], "message": err[1]})
        else:
            out[key] = feats
    return out


def _run_feat_worker(i: int) -> tuple[str, str, Feats | None, tuple[str, str] | None]:
    key, source, lines, units, sender = _POOL["items"][i]
    try:
        return key, source, line_features(lines, _POOL["stats"], sender, feature_set=_POOL["fs"], units=units), None
    except Exception as e:
        return key, source, None, (type(e).__name__, str(e)[:300])


def process(raws: Sequence[RawMail], *, model: NoiseModel | None, profile: Profile, threshold: float | DecisionPolicy,
            smooth: float, sentence_split: bool, match_threshold: float, jobs: int = 1, chunk: int = 500,
            max_lines: int = 5000, failures: list[dict] | None = None,
            participants_extra: Iterable[str] = (), prior: Iterable[dict] | None = None,
            hasher: Any = None, keep_latest_only: bool = False,
            disabled_rules: Iterable[str] = (), offline: bool = False) -> RunResult:
    """disabled_rules: 止める強制規則（モデルの規則の点検、または calibrate の方針ファイルの結果）。
    participants_extra: 全メールの参加者に足すアドレス（メールボックスの持ち主）。
    prior/hasher: 過去の取り込みのメール（PriorIndex の項目）と、4-gram・アドレスのハッシュ関数。
    引用が過去のメールと一致し、参加者の条件を満たせば、未照合の引用にせず参照にする。
    keep_latest_only: 後のメールが前のメールを丸ごと引用し、参加者が同じかそれ以上なら、引用を参照に置き換えず
    後のメールに残す（前のメールの引用部分は、後のメールに含まれるなら、行を作るときに省ける）。"""
    participants_extra = tuple(participants_extra or ())
    # 同じキーが重なったら、番号を足す（照合と親子の取り違えを防ぐ）。足した名前が、元から有る別のキーや、
    # 既に使った名前とぶつからないよう、空きが見つかるまで番号を進める
    original = {r.key for r in raws}
    used: set[str] = set()
    for r in raws:
        if r.key in used:
            n = 2
            while f"{r.key}~{n}" in used or f"{r.key}~{n}" in original:
                n += 1
            r.key = f"{r.key}~{n}"
        used.add(r.key)
    failures = failures if failures is not None else []
    parsed = []
    seg_status: dict[str, str] = {}
    for r in raws:
        lines = split_lines(r.body)
        try:
            units, own = segment_mail(lines, own_header_at_top=(r.origin != "eml"))
        except Exception as e:
            # 引用の分割に失敗 → 全体を新しく書かれた 1 通として扱う（引用の照合・ヘッダの取り出しはしない）
            failures.append(_error_row(r.source, "segment", e, r.key))
            units, own = [Unit("new", list(range(len(lines))))], None
            seg_status[r.key] = "segment_failed"
        parsed.append((r, lines, units, _merge_meta(r.meta, own)))
    stats = LineStats.build((r.body, meta.sender.key()) for r, _, _, meta in parsed)

    def keep_all(lines: Sequence[Line], structural: set[int]) -> list[Decision]:
        return [Decision(False, "quote_header", 1.0, "structure:header", "", ln.text) if i in structural
                else Decision(True, "body", 0.0, "no-model", ln.body, "") for i, ln in enumerate(lines)]

    # 分類: まとめて処理する（特徴量は並列、埋め込みはまとめて計算）。メモリを使い切らないよう、chunk 通ずつ
    decisions: dict[str, list[Decision]] = {}
    noise_status: dict[str, str] = {}
    for c0 in range(0, len(parsed), chunk):
        part = parsed[c0:c0 + chunk]
        todo = []
        for r, lines, units, meta in part:
            if model is not None and r.key in seg_status:
                decisions[r.key] = keep_all(lines, set())
                continue
            structural = ({k for u in units for k in u.header_lines} if model is None
                          else structural_lines(lines, units))
            if model is None or not lines:
                decisions[r.key] = keep_all(lines, structural)
            elif len(lines) > max_lines:
                decisions[r.key] = keep_all(lines, set())
                noise_status[r.key] = "noise_skipped"
            else:
                todo.append((r, lines, units, meta, structural))
        if not todo:
            continue
        feats_by = _run_features(todo, stats, model.feature_set, jobs, failures)
        try:
            model.warm([ln.text for r, lines, *_ in todo if r.key in feats_by for ln in lines])
        except Exception as e:  # noqa: BLE001 - Preserve mail content on embedding failure.
            failures.append(_error_row("（まとめた埋め込み）", "embed", e))
            for r, lines, *_ in todo:
                decisions[r.key] = keep_all(lines, set())
                noise_status[r.key] = "noise_failed"
            continue
        for r, lines, units, meta, structural in todo:
            if r.key not in feats_by:          # 特徴量の計算に失敗（failures に記録済み）
                decisions[r.key] = keep_all(lines, set())
                noise_status[r.key] = "noise_failed"
                continue
            try:
                feats = feats_by[r.key]
                proba = model.predict(feats, [ln.text for ln in lines], smooth=smooth)
                decisions[r.key] = decide_lines(lines, proba, feats.col("header.address_continued"), profile=profile,
                                                threshold=threshold, sentence_split=sentence_split,
                                                structural=structural, disabled_rules=disabled_rules, offline=offline)
            except Exception as e:
                # 分類に失敗したメールは、何も消さずに残す（黙って本文を失わない）
                failures.append(_error_row(r.source, "noise", e, r.key))
                decisions[r.key] = keep_all(lines, set())
                noise_status[r.key] = "noise_failed"
    if model is not None and model.emb is not None:
        model.emb.embedder.save_cache()

    messages: dict[str, Message] = {}
    quoted: dict[str, list[tuple[int, Unit, str]]] = defaultdict(list)
    seg_rows: dict[tuple[str, int, str], dict] = {}
    removed: list[dict] = []
    for r, lines, units, meta in parsed:
        ds = decisions[r.key]
        for u_i, u in enumerate(units):
            for k in u.header_lines + u.lines + u.context_lines:
                d = ds[k]
                if d.removed_text or d.flag:
                    removed.append({"key": r.key, "unit": u_i, "line": k,
                                    "action": "flag" if d.keep and not d.removed_text else "remove",
                                    "label": d.label, "reason": d.reason, "score": round(d.score, 3),
                                    "text": d.removed_text or lines[k].text})

        def kept(idx: Sequence[int], ds: list[Decision] = ds) -> str:
            return "\n".join(ds[k].kept_text for k in idx if ds[k].keep and ds[k].kept_text)

        new = units[0]
        ctx = kept(new.context_lines)
        text = display_text(r.body) if r.key in seg_status else kept(new.lines)
        messages[r.key] = Message(key=r.key, source=r.source, meta=meta, text=text,
                                  context="\n".join("> " + t for t in ctx.split("\n") if t),
                                  n_lines=len(lines), n_removed=sum(1 for d in ds if not d.keep),
                                  n_flagged=sum(1 for d in ds if d.keep and d.flag),
                                  status="+".join(x for x in (seg_status.get(r.key), noise_status.get(r.key)) if x)
                                  or "ok", origin_id=r.origin_id,
                                  participants=participants_of(meta, participants_extra))
        seg_rows[(r.key, 0, "new")] = {"key": r.key, "unit": 0, "kind": "new", "status": "new", "ref": "",
                                       "score": "", "from": meta.sender.label(), "date": meta.date_iso,
                                       "subject": meta.subject, "text": messages[r.key].text}
        if new.context_lines:
            seg_rows[(r.key, 0, "context")] = {"key": r.key, "unit": 0, "kind": "context", "status": "context",
                                               "ref": "", "score": "", "from": "", "date": "", "subject": "",
                                               "text": messages[r.key].context}
        for u_i, u in enumerate(units[1:], 1):
            quoted[r.key].append((u_i, u, kept(u.lines)))

    # 引用の照合: 手元のメールと重複 → 参照に置き換える。無い → 復元したメールとして残す。
    # 参照に置き換えるのは、参照先の本文を見られる人（参照先の参加者）が、引用した側の参加者を全部含むときだけ。
    # 含まないとき（返信には入ったが、元のメールの宛先には無い人がいる）は、引用を本文に残す（文脈を失わず、
    # 参照先をつないで見せることによる漏えいもしない）
    index = ShingleIndex()
    for m in messages.values():
        index.add(m.key, _shingles(m.text))
    prior_index = PriorIndex(prior) if (prior and hasher is not None) else None

    def holder_participants(ref: str) -> frozenset:
        """参照先の本文を収めている行の参加者（復元したメールは、それを引用したメールの行に入る）。"""
        h = messages[ref]
        while h.restored and h.from_key and h.from_key in messages:
            h = messages[h.from_key]
        return h.participants

    order = sorted(messages.values(), key=lambda m: (time_key(m.meta), m.key))
    resolved: dict[str, list[str]] = defaultdict(list)
    for m in order:
        for u_i, u, text in quoted.get(m.key, []):
            sh = _shingles(text)
            ref, cov_q, cov_c = index.best(sh, exclude={m.key})
            row = {"key": m.key, "unit": u_i, "kind": "quoted", "from": u.meta.sender.label(),
                   "date": u.meta.date_iso, "subject": u.meta.subject, "score": round(cov_q, 3),
                   "score_ref": round(cov_c, 3)}
            ref_sh = index.sets.get(ref, set()) if ref else set()
            # 一致の判定:
            #   ・引用側の包含率が高い（引用の内容の大半が、手元のメールにある）
            #   ・または、候補（手元のメール）が引用に丸ごと含まれる。ただし、短い候補は他の引用にも偶然含まれやすいので、
            #     候補が十分長く（4-gram が MIN_REF_SHINGLES 以上）、引用側の包含率も MIN_QUOTE_COVER 以上のときだけ
            matched = bool(ref) and (cov_q >= match_threshold or (
                cov_c >= match_threshold and cov_q >= MIN_QUOTE_COVER and len(ref_sh) >= MIN_REF_SHINGLES))
            acl_ok = matched and holder_participants(ref) >= m.participants
            # 後のメールが前の原本を丸ごと引用し、参加者が同じかそれ以上 → 前のメールは後のメールに置き換えられる
            supersedes = (matched and not messages[ref].restored and cov_c >= SUPERSEDE_COVER
                          and m.participants >= messages[ref].participants
                          and is_before(messages[ref].meta, m.meta) is True)
            if supersedes:
                messages[ref].superseded_by = m.key       # 時刻順に回すので、最後に残るのが最新
            # 一致しても、引用にしか無い行（手元のメールに無い記述）は、必ず求めて残す（黙って消さない）
            extra = _extra_lines(text, ref_sh) if matched else ""
            prior_hit = None
            if not matched and prior_index is not None and len(sh) >= 8:
                hsh = {hasher(x) for x in sh}
                i, p_cov_q, _p_cov_c, domain = prior_index.best(hsh)
                if i >= 0 and p_cov_q >= match_threshold:
                    doc, parts_h, p_sh, _tau = prior_index.items[i]
                    mine_h = {hasher("addr:" + a) for a in m.participants}
                    if parts_h >= mine_h:
                        lines = []
                        for line in text.split("\n"):
                            lsh = {hasher(x) for x in _shingles(line)} & domain
                            if not lsh or len(lsh - p_sh) / len(lsh) >= 0.5:
                                lines.append(line)
                        prior_hit = ("prior:" + doc, "\n".join(lines))
            if len(sh) < 8:
                row.update(status="empty", ref="", text=text)
                resolved[m.key].append("")
            elif matched and (not acl_ok or (keep_latest_only and supersedes)):
                # 一致したが、参照に置き換えない（参加者が違う / 最新のメールに残す）→ 本文に残す
                status = "kept_latest" if (keep_latest_only and supersedes and acl_ok) else "kept_acl"
                row.update(status=status, ref=ref, text=text)
                resolved[m.key].append(ref)
                m.quoted_inline.append((status, text))
            elif matched and len(fold_for_match(extra)) < MIN_EXTRA_CHARS:
                # 引用の内容は、手元のメールで全部わかる → 参照に置き換える
                row.update(status="duplicate", ref=ref, text="")
                resolved[m.key].append(ref)
                m.quote_refs.append(ref)
            elif matched:
                # 引用側にしか無い記述がある → 参照に置き換え、その行だけを残す
                row.update(status="duplicate_extra", ref=ref, text=extra)
                resolved[m.key].append(ref)
                m.quote_refs.append(ref)
                m.quoted_extra = "\n".join(x for x in (m.quoted_extra, f"[{ref} の引用にだけある記述]\n{extra}") if x)
            elif prior_hit is not None:
                # 過去の取り込みのメールと一致（参加者の条件も満たす）→ 参照に置き換える（未照合の引用にしない）
                pref, pextra = prior_hit
                resolved[m.key].append("")
                m.quote_refs.append(pref)
                if len(fold_for_match(pextra)) >= MIN_EXTRA_CHARS:
                    row.update(status="duplicate_prior_extra", ref=pref, text=pextra)
                    m.quoted_extra = "\n".join(x for x in (m.quoted_extra, f"[過去に取り込んだメールの引用にだけある記述]\n{pextra}") if x)
                else:
                    row.update(status="duplicate_prior", ref=pref, text="")
            else:
                rkey = f"{m.key}#q{u_i}"
                messages[rkey] = Message(key=rkey, source=f"{m.source}（引用 {u_i}）", meta=u.meta, text=text,
                                         restored=True, from_key=m.key, n_lines=len(u.lines))
                index.add(rkey, sh)
                row.update(status="restored", ref=rkey, text=text)
                resolved[m.key].append(rkey)
            seg_rows[(m.key, u_i, "quoted")] = row

    # 置き換えられたメールの引用部分が、置き換えたメールの引用に含まれるか（含まれれば、行を作るときに省ける）
    def quote_shingles(key: str) -> set[str]:
        out: set[str] = set()
        for _u_i, _u, text in quoted.get(key, []):
            out |= _shingles(text)
        out |= _shingles(messages[key].context)
        return out

    for m in list(messages.values()):
        if m.superseded_by and m.superseded_by in messages:
            mine = quote_shingles(m.key) | _shingles(m.quoted_extra)
            if mine:
                theirs = quote_shingles(m.superseded_by)
                m.quotes_redundant = len(mine & theirs) / len(mine) >= SUPERSEDE_COVER
    segments = sorted(seg_rows.values(), key=lambda s: (s["key"], s["unit"], s["kind"] != "new"))

    def set_parent(child: str, parent: str, basis: str) -> None:
        if not parent or child == parent or messages[child].parent:
            return
        p = parent
        while p:                         # 循環を作らない
            if p == child:
                return
            p = messages[p].parent if p in messages else ""
        messages[child].parent, messages[child].parent_basis = parent, basis

    by_msgid = {m.meta.message_id: m.key for m in messages.values() if m.meta.message_id}
    for key in [m.key for m in order]:
        m = messages[key]
        chain = [k for k in resolved.get(key, []) if k]
        if m.meta.in_reply_to and m.meta.in_reply_to in by_msgid:
            set_parent(key, by_msgid[m.meta.in_reply_to], "header")
        elif m.meta.references and m.meta.references[-1] in by_msgid:
            set_parent(key, by_msgid[m.meta.references[-1]], "header")
        if chain:
            set_parent(key, chain[0], "quote")
        for a, b in zip(chain, chain[1:]):
            if messages[a].restored:
                set_parent(a, b, "quote_chain")

    def root_of(key: str) -> str:
        while messages[key].parent:
            key = messages[key].parent
        return key

    # 引用の連なりの奥にあった、復元したメールが、どこにもつながらないとき（連なりの前の 1 通に、既に別の親がある）:
    # 引用した側のスレッドの根より古ければ、その根の親にする（会話の始まりとして、同じスレッドに入れる）
    has_child = {m.parent for m in messages.values() if m.parent}
    for m in list(messages.values()):
        if not m.restored or m.parent or m.key in has_child or not m.from_key:
            continue
        root = root_of(m.from_key)
        r = messages[root]
        if root != m.key and not r.parent and (date_utc(r.meta.date_iso) is None or is_before(m.meta, r.meta)):
            set_parent(root, m.key, "quote_order")
    # 件名の照合（返信・転送の印があるのに、親が分からないメール）: 同じ件名で、参加者が重なる、直前のメール
    by_subject: dict[str, list[Message]] = defaultdict(list)
    for m in messages.values():
        if subject_norm(m.meta.subject):
            by_subject[subject_norm(m.meta.subject)].append(m)
    for m in list(messages.values()):
        if m.parent or not m.meta.date_iso or not _RE_REPLY_PREFIX.match(nfkc(m.meta.subject or "")):
            continue
        people = {a.key() for a in [m.meta.sender, *m.meta.to, *m.meta.cc] if a.key()}
        cands = [c for c in by_subject[subject_norm(m.meta.subject)]
                 if c.key != m.key and is_before(c.meta, m.meta)
                 and people & {a.key() for a in [c.meta.sender, *c.meta.to, *c.meta.cc] if a.key()}]
        if cands:
            set_parent(m.key, max(cands, key=lambda c: time_key(c.meta)).key, "subject")
    return RunResult(list(messages.values()), segments, removed, failures)


def conversation_rows(messages: Sequence[Message]) -> list[dict]:
    """スレッドごとに、親 → 子の順（同じ親の子は時刻順）に並べた会話の流れ。"""
    by_key = {m.key: m for m in messages}
    children: dict[str, list[Message]] = defaultdict(list)
    roots = []
    for m in messages:
        (children[m.parent] if m.parent in by_key else roots).append(m)

    def sort_key(m: Message) -> tuple:
        return (time_key(m.meta), m.key)

    rows: list[dict] = []
    for root in sorted(roots, key=sort_key):
        order = 0
        stack = [(root, 0)]
        while stack:
            m, depth = stack.pop()
            order += 1
            rows.append({"thread_id": root.key, "order": order, "depth": depth, "key": m.key,
                         "date": m.meta.date_iso or m.meta.date_raw, "from": m.meta.sender.label(),
                         "to": "; ".join(a.label() for a in m.meta.to),
                         "cc": "; ".join(a.label() for a in m.meta.cc), "subject": m.meta.subject,
                         "restored": int(m.restored), "parent": m.parent, "parent_basis": m.parent_basis,
                         "text": m.text, "context": m.context, "quoted_extra": m.quoted_extra})
            for c in sorted(children.get(m.key, []), key=sort_key, reverse=True):
                stack.append((c, depth + 1))
    return rows


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(v: Any) -> Any:
    """Excel で開いたとき数式として実行されないよう、= + - @ で始まる文字列の先頭に ' を付ける（CSV インジェクション対策）。
    原文と 1 文字違うので、照合に使うときは --no-csv-escape で書き出す。"""
    return "'" + v if isinstance(v, str) and v.startswith(_FORMULA_START) else v


def _write_csv(path: Path, rows: Sequence[dict], columns: Sequence[str], *, escape: bool = True) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(columns), extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow({k: _csv_safe(v) for k, v in row.items()} if escape else row)
    os.replace(tmp, path)        # 書き込みの途中で落ちても、半端なファイルを残さない


def cmd_run(args: argparse.Namespace) -> None:
    out = Path(args.out)
    if out.exists() and not out.is_dir():
        raise SystemExit(f"[中止] --out はフォルダを指定してください（ファイルがあります）: {out}")
    if out.exists() and any(out.iterdir()) and not args.overwrite:
        raise SystemExit(f"[中止] 出力フォルダが空ではありません: {out}（上書きするなら --overwrite）")
    if not args.model and not args.no_noise:
        raise SystemExit("[中止] --model（学習済みのモデルのフォルダ）か、--no-noise（ノイズ除去なし）を指定してください")
    if args.model and not args.model_sums:
        raise SystemExit("[中止] --model には --model-sums（モデルのフォルダの外に保管した SHA256SUMS）が必要です")
    overrides = dict(kv.split("=", 1) for kv in args.col)
    t0 = time.time()
    model = (NoiseModel.load(Path(args.model), Path(args.model_sums),
                             embed_model=Path(args.embed_model) if args.embed_model else None,
                             emb_cache=Path(args.emb_cache) if args.emb_cache else None) if args.model else None)
    failures: list[dict] = []
    raws = iter_inputs(Path(args.input), overrides, args.sheet, failures)
    # しきい値・平滑化の重みは、指定が無ければ、学習時にモデルへ保存した値を使う
    pol_file = load_policy_file(Path(args.policy), model) if args.policy else None
    disabled = (pol_file["disabled_rules"] if pol_file else model.info.get("disabled_rules", []) if model else [])
    if pol_file and (args.threshold is not None or pol_file["profile"] != args.profile
                     or args.smooth not in (None, pol_file["smooth"])):
        raise SystemExit("[中止] calibrated policy conflicts with threshold or profile")
    if args.threshold is None and pol_file:
        key = "policy_label" if pol_file.get("mode") == "label" and pol_file.get("policy_label") else "policy"
        args.threshold = DecisionPolicy.from_dict(pol_file[key])
    if args.threshold is None:
        # 学習時に交差検証で決めた判定の方針（消す・印を付ける）。古いモデルは保存したしきい値だけ
        key = "policy_label" if model and model.info.get("policy_mode") == "label" else "policy"
        args.threshold = (DecisionPolicy.from_dict(model.info[key]) if model and model.info.get(key)
                          else float(model.info.get("threshold", 0.9)) if model else 0.9)
    if args.smooth is None:
        args.smooth = float(model.info.get("smooth", 0.0)) if model else 0.0
    res = process(raws, model=model, profile=PROFILES[args.profile], threshold=args.threshold, smooth=args.smooth,
                  sentence_split=args.sentence_split, match_threshold=args.match_threshold, jobs=args.jobs,
                  max_lines=args.max_lines, failures=failures, disabled_rules=disabled, offline=bool(pol_file))
    esc = not args.no_csv_escape
    conv = conversation_rows(res.messages)
    thread_of = {r["key"]: r["thread_id"] for r in conv}
    out.mkdir(parents=True, exist_ok=True)
    msg_rows = [{"thread_id": thread_of.get(m.key, ""), "key": m.key, "restored": int(m.restored),
                 "source": m.source, "date": m.meta.date_iso,
                 "date_utc": (lambda d: d.isoformat() if d else "")(date_utc(m.meta.date_iso)),
                 "date_raw": m.meta.date_raw,
                 "date_conf": m.meta.date_conf, "from": m.meta.sender.label(),
                 "to": "; ".join(a.label() for a in m.meta.to), "cc": "; ".join(a.label() for a in m.meta.cc),
                 "bcc": "; ".join(a.label() for a in m.meta.bcc), "subject": m.meta.subject,
                 "message_id": m.meta.message_id, "in_reply_to": m.meta.in_reply_to,
                 "attachments": "; ".join(m.meta.attachments), "meta_origin": m.meta.origin, "parent": m.parent,
                 "parent_basis": m.parent_basis, "n_lines": m.n_lines, "n_removed": m.n_removed, "n_flagged": m.n_flagged,
                 "text_chars": len(m.text), "status": m.status} for m in res.messages]
    _write_csv(out / "messages.csv", msg_rows, list(msg_rows[0].keys()) if msg_rows else ["key"], escape=esc)
    _write_csv(out / "conversation.csv", conv,
               ["thread_id", "order", "depth", "key", "date", "from", "to", "cc", "subject", "restored", "parent",
                "parent_basis", "text", "context", "quoted_extra"], escape=esc)
    _write_csv(out / "segments.csv", res.segments,
               ["key", "unit", "kind", "status", "ref", "score", "score_ref", "from", "date", "subject", "text"],
               escape=esc)
    _write_csv(out / "removed.csv", res.removed, ["key", "unit", "line", "action", "label", "reason", "score", "text"],
               escape=esc)
    _write_csv(out / "failed.csv", res.failures, ["key", "source", "stage", "error", "message"], escape=esc)
    n_orig = sum(1 for m in res.messages if not m.restored)
    run = {"version": VERSION, "input": str(args.input), "n_input": len(raws), "n_messages": n_orig,
           "n_restored": len(res.messages) - n_orig, "n_threads": len({r["thread_id"] for r in conv}),
           "quoted": dict(Counter(s["status"] for s in res.segments if s["kind"] == "quoted")),
           "profile": args.profile, "smooth": args.smooth,
           "threshold": args.threshold.to_dict() if isinstance(args.threshold, DecisionPolicy) else args.threshold,
           "sentence_split": args.sentence_split, "match_threshold": args.match_threshold,
           "model": str(args.model or "なし"), "model_info": model.info if model else {},
           "parent_basis": dict(Counter(m.parent_basis or "（なし）" for m in res.messages)),
           "removed_reasons": dict(Counter(r["reason"].split(":")[0] + ":" + r["label"] for r in res.removed)),
           "status": dict(Counter(m.status for m in res.messages)),
           "failures": dict(Counter(f["stage"] for f in res.failures)), "csv_escape": esc,
           "seq": bool(model and model.seq is not None), "embed": bool(model and model.emb is not None),
           "libs": _lib_versions(), "seconds": round(time.time() - t0),
           "created": datetime.now().isoformat(timespec="seconds")}
    (out / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: run[k] for k in ("n_input", "n_messages", "n_restored", "n_threads", "quoted",
                                          "parent_basis", "status", "failures", "seconds")}, ensure_ascii=False))
    if res.failures:
        print(f"[注意] 失敗 {len(res.failures)} 件（failed.csv）。分類に失敗したメールは、何も消さずに残しています")
    print(f"書き出し: {out}（messages.csv・conversation.csv・segments.csv・removed.csv・failed.csv・run.json。"
          "原文を含むのでコミットしない）")


# =============================================================================
# 11. コマンド
# =============================================================================
def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="メールの取り込み・構造化・ノイズ除去・会話の流れ")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="eml・CSV・Excel を処理して、メタ情報・会話の流れ・除いた部分を書き出す")
    r.add_argument("--input", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--model", default="", help="train で作ったモデルのフォルダ")
    r.add_argument("--no-noise", action="store_true", help="ノイズ除去をしない（構造化・引用・スレッドだけ）")
    r.add_argument("--profile", choices=sorted(PROFILES), default="evidence")
    r.add_argument("--model-sums", default="",
                   help="モデルのフォルダの外に保管した SHA256SUMS（train が出力したものを、信頼できる場所に複写しておく）")
    r.add_argument("--threshold", type=lambda value: nd.checked_threshold(float(value)), default=None, help="省略時は、モデルに保存した値（無ければ 0.9）")
    r.add_argument("--policy", default="", help="calibrate が作った方針ファイル（対象データで決め直したしきい値・止める規則）")
    r.add_argument("--smooth", type=float, default=None,
                   help="行の並びの平滑化の重み（0〜1）。省略時は、モデルに保存した値（無ければ 0）")
    r.add_argument("--sentence-split", action="store_true", help="挨拶と本文が同居する行で、挨拶の文だけを落とす")
    r.add_argument("--match-threshold", type=float, default=0.6, help="引用を、手元のメールと同じとみなす重なり率")
    r.add_argument("--col", action="append", default=[], help="列名の指定（例: text=本文 from=差出人 date=送信日時）")
    r.add_argument("--sheet", default="")
    r.add_argument("--embed-model", default="", help="埋め込みを使うモデルのとき: 学習時と同じ埋め込みモデルのフォルダ")
    r.add_argument("--emb-cache", default="", help="埋め込みのキャッシュ（.npz。リポジトリ内・コミットしない場所）")
    r.add_argument("--jobs", type=int, default=default_jobs(), help="特徴量の計算の並列数")
    r.add_argument("--max-lines", type=int, default=5000, help="これより行の多いメールは、分類しない（何も消さない）")
    r.add_argument("--no-csv-escape", action="store_true", help="= + - @ で始まるセルの先頭に ' を付けない")
    r.add_argument("--overwrite", action="store_true")
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("calibrate", help="対象データ（正解付き）で、しきい値と強制規則を決め直す（学習し直さない）")
    c.add_argument("--model", required=True)
    c.add_argument("--model-sums", required=True)
    c.add_argument("--gold-dir", required=True, help="対象データ（gold_sample.parquet と gold_labels.json の形）")
    c.add_argument("--out", required=True, help="方針ファイル（.json）")
    c.add_argument("--profile", choices=sorted(PROFILES), default="evidence")
    c.add_argument("--budget", type=float, default=BODY_FP_BUDGET, help="本文誤削除の予算（100 通あたりの行数）")
    c.add_argument("--flag-budget", type=float, default=FLAG_BUDGET)
    c.add_argument("--rule-precision", type=float, default=0.98, help="強制規則に求める適合率")
    c.add_argument("--label-thresholds", action="store_true", help="ラベルごとのしきい値を run の既定にする")
    c.add_argument("--min-mails-per-label", type=int, default=200,
                   help="ラベルごとのしきい値を作る最小の通数（少ないと過適合するので作らない）")
    c.add_argument("--jobs", type=int, default=default_jobs())
    c.add_argument("--overwrite", action="store_true")
    c.set_defaults(func=cmd_calibrate)

    t = sub.add_parser("train", help="目視ゴールドで学習し、モデルのフォルダを作る")
    t.add_argument("--gold-dir", required=True, help="gold_sample.parquet と gold_labels.json のあるフォルダ")
    t.add_argument("--out", required=True)
    t.add_argument("--feature-set", choices=FEATURE_SETS, default="v4")
    t.add_argument("--embed-model", default="", help="埋め込みモデルのフォルダ（例: ruri-v3-30m）。指定すると、埋め込みの MLP を重ねる")
    t.add_argument("--emb-cache", default="", help="埋め込みのキャッシュ（.npz。リポジトリ内・コミットしない場所）")
    t.add_argument("--seq", action="store_true", help="行の並びのモデル（BiGRU）を学習する（torch が要る）")
    t.add_argument("--no-sudachi", action="store_true", help="互換引数。品詞列は常に固定値")
    t.add_argument("--jobs", type=int, default=default_jobs())
    t.add_argument("--group", choices=("sender", "mail", "corpus"), default="sender")
    t.add_argument("--rule-audit", action="store_true",
                   help="強制規則を正解データで点検し、適合率が目標を下回ると言える規則を、このモデルでは止める")
    t.add_argument("--tune", type=int, default=0, help="HGB の設定の候補数（0 で探索しない。既定の設定も候補に入る）")
    t.add_argument("--tune-time", type=float, default=None, help="探索の時間の上限（秒）")
    t.add_argument("--dev-only", action="store_true", help="互換引数。学習対象は常に train")
    t.add_argument("--seed", type=int, default=0)
    t.add_argument("--threshold", type=lambda value: nd.checked_threshold(float(value)), default=None,
                   help="消すしきい値を固定する。省略時は、交差検証で本文誤削除の予算（100 通あたり 10 行）から決める")
    t.add_argument("--smooth", type=float, default=0.0)
    t.add_argument("--mail-share", action="store_true", help="メールの構成比（メルマガ・自動通知の度合い）を行に重ねる")
    t.add_argument("--crf", action=argparse.BooleanOptionalAction, default=True,
                   help="行の並びの CRF を学習し、HGB の確率と平均する（--no-crf で外す）")
    t.add_argument("--crf-weight", type=float, default=None, help="省略時は、内側の交差検証で選ぶ")
    t.add_argument("--label-thresholds", action="store_true",
                   help="本文誤削除の予算を予測ラベルの間に配分した、ラベルごとのしきい値を run の既定にする")
    t.add_argument("--rounds", type=int, default=None,
                   help="木の本数を固定する。省略時は、内側の交差検証で R@10 が最良の本数を選び、しきい値も決める")
    t.add_argument("--overwrite", action="store_true")
    t.set_defaults(func=cmd_train)

    e = sub.add_parser("evaluate", help="改良前と改良後を、同じ分割・同じ行頻度の条件で比べる")
    e.add_argument("--gold-dir", required=True)
    e.add_argument("--group", choices=("sender", "mail", "corpus"), default="sender",
                   help="分割の単位。corpus は、学習に使っていないコーパスでの精度（他のデータへの持ち運びやすさ）を測る")
    e.add_argument("--rule-audit", action="store_true", help="強制規則の点検をかけた判定も比べる")
    e.add_argument("--calib-mails", type=int, nargs="*", default=[],
                   help="互換引数。評価データによる校正は R1 では使用不可")
    e.add_argument("--tune", type=int, default=0, help="分割ごとに HGB の設定を探す（候補数）")
    e.add_argument("--tune-time", type=float, default=None)
    e.add_argument("--folds", type=int, default=5)
    e.add_argument("--seeds", type=int, default=3)
    e.add_argument("--threshold", type=lambda value: nd.checked_threshold(float(value)), nargs="+", default=[0.9, 0.93, 0.95, 0.97],
                   help="複数を指定すると、しきい値ごとに採点する（学習は 1 回。精度と再現率の釣り合いを、同じ本文誤削除で比べる）")
    e.add_argument("--stats", nargs="+", choices=("batch", "unseen"), default=["unseen"], help="unseen のみ。batch は使用不可")
    e.add_argument("--feature-sets", nargs="+", choices=FEATURE_SETS, default=["v4"])
    e.add_argument("--embed-model", default="", help="指定すると「HGB」と「HGB+埋め込み」を比べる")
    e.add_argument("--emb-cache", default="")
    e.add_argument("--seq", action="store_true", help="行の並びのモデル（BiGRU）も比べる")
    e.add_argument("--no-sudachi", action="store_true")
    e.add_argument("--jobs", type=int, default=default_jobs())
    e.add_argument("--models", nargs="+", choices=("hgb", "catboost"), default=["hgb"])
    e.add_argument("--smooth", nargs="+", type=float, default=[0.5])
    e.add_argument("--rounds", type=int, default=None, help="木の本数を固定する（省略時は分割ごとに選ぶ）")
    e.add_argument("--mail-share", action="store_true", help="メールの構成比を重ねた構成も比べる")
    e.add_argument("--crf", action="store_true", help="CRF と平均した判定も比べる（--rounds を指定しないとき）")
    e.add_argument("--crf-weight", type=float, default=None, help="CRF の周辺確率の重み（省略時は内側の交差検証で選ぶ）")
    e.add_argument("--protect", choices=("on", "off", "both"), default="both",
                   help="短い会話文の保護（相槌を消さない規則）をかけて採点するか。both は両方を出す")
    e.add_argument("--overwrite", action="store_true")
    e.add_argument("--out", default="", help="結果の CSV（原文は含まない）")
    e.set_defaults(func=cmd_evaluate)

    args = ap.parse_args(argv)
    # BLAS と OpenMP のスレッド数は compute_threads の設定に従う。
    n = str(compute_threads())
    for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(var, n)
    try:
        from threadpoolctl import threadpool_limits
    except ImportError:
        args.func(args)
        return
    with threadpool_limits(int(n)):
        args.func(args)


if __name__ == "__main__":
    main()
