# メール前処理の独立評価

この実験経路は既存 mail_ingest の分類器・CLI・artifact や本番取り込みを変更しない。実データの旧ラベルを正解に自動変換しない。合成データでの値は実運用の性能を示さない。dataset_kind は synthetic / real を明示し、実データは匿名化と適切な管理のもとで別途準備する。

## アノテーション

構造は CONTENT（情報・会話）、HEADER（伝送構造）、SIGNATURE（署名）、LEGAL_FOOTER（法的定型）、SOCIAL（挨拶等）、SEPARATOR（装飾）、OTHER の７種。保持必要性 KEEP / EXCLUDE / UNKNOWN は構造とは独立し、引用・署名・定型であるだけでは除外しない。重要度 CRITICAL / NORMAL / UNKNOWN のうち CRITICAL は KEEP が必須。会話機能は APPROVAL, ACKNOWLEDGEMENT, REJECTION, REQUEST, QUESTION, ANSWER, REPORT, CORRECTION, CANCELLATION, CONDITION, APOLOGY, HOLD, THANKS, GREETING, COMMITMENT の複数ラベルで、[] は確認済み該当なし、null は未注釈を表す。quote_depth は非負整数または不明の null。

UTF-8 JSON の schema_version は 1。dataset_id、dataset_kind、annotation_policy_version、records を指定する。各 record は mail_id、corpus_id、sender_group_id、thread_group_id、duplicate_group_id、subject、text、spans を持つ。グループ ID は匿名化済み識別子、未知は null。件名は context であり評価対象ではない。各 span は start、end、structure、retention、importance、speech_acts、quote_depth を持ち、Python Unicode code point の原文の半開区間として整列し、空白や CRLF を含む全体を重複・欠落なく覆う。正規化後の位置を原文 offset として使わない。

## 分割と学習

送信者、スレッド、duplicate group、および NFKC と空白正規化後の本文 SHA-256 で連結成分を作る。近似重複は duplicate_group_id で指定し、自動検出は提供しない。null は結合せず、不明件数と送信者分離の限界を manifest に記録する。６成分未満は拒否する。最初に train ３、dev・calibration・test 各１を確保し、残りを 60:20:10:10 の最大剰余法で割り当てる。manifest の割合は目標と実績を別々に記載する。

`baseline` と `score` の評価対象は dev のみ。`features --mode dev` は train で頻度統計を fit し、train と dev を変換する。`features --mode oof` は fold ごとに学習側で fit し、その fold の検証側を変換する。`compare`、`sequence`、`tabular_compare` は train 内 OOF と、train 全体で学習して dev で評価した結果を報告する。この二つの結果から独立 test 性能を判断することはできない。

分割作成時には calibration と test についても構造・件数を集計する。これらの分割は将来の校正と独立評価用に確保し、現段階では学習・性能評価・校正・閾値選定のいずれにも使用しない。train の３-fold OOF 計画は各メールを一度検証し、成分を分離する。Nested OOF では内部学習 fold ごとに TF-IDF、LR、Embedding 分類ヘッド、頻度統計を学習・生成し、検証対象を混入させない。

`TRAINING_GATE=HOLD` の間、real と宣言されたデータで許可する操作は構造検証と分割準備に限る。公開評価・学習 API と CLI は synthetic 宣言を要求する。合成結果は処理契約を確認するための技術検証であり、商用性能を実証するには別途評価が必要である。実データ実行の解禁には後続工程で正式な承認契約を定める必要がある。

`dataset_kind` は入力側の自己申告であり、来歴の証明には別途確認が要る。この guard の適用範囲は公開実行経路での誤操作防止に限られ、任意の Python 実行を隔離する機能は持たない。

## 指標と予測

予測 JSON は dataset_sha256、manifest_sha256、records を持ち、各 record は mail_id と、原文を完全に覆う start/end/action の spans を持つ。action は KEEP、EXCLUDE、REVIEW。REVIEW は保留であり検索用 KEEP ではない。span の交差ごとに非空白 Unicode code point を数える。KEEP のうち EXCLUDE されなかった割合が本文保持率、KEEP と予測された割合が検索可能本文率。既知の KEEP/EXCLUDE に対する EXCLUDE 予測を分母とする正解 EXCLUDE の割合が除外 precision、正解 EXCLUDE 中で EXCLUDE された割合が recall。UNKNOWN は主要精度指標から除き、文字数・メール数と UNKNOWN に対する除外を別途報告する。REVIEW 率の分母は全非空白文字。分母ゼロは null。構造別、メール別、成分別も出力する。

KEEP_ALL は全範囲を KEEP。CONSERVATIVE_SEPARATOR は独立行の同一 ASCII 装飾文字 - = _ * が３文字以上連続する部分のみ EXCLUDE、前後の空白と改行は KEEP。いずれも正解を参照せず、既存分類器の結果ではない。

## CLI

```sh
python -m eval.mail_preprocess validate --dataset synthetic.json
python -m eval.mail_preprocess split --dataset synthetic.json --seed 42 --out splits.json
python -m eval.mail_preprocess baseline --dataset synthetic.json --splits splits.json --out baseline-output
python -m eval.mail_preprocess score --dataset synthetic.json --splits splits.json --predictions baseline-output/keep_all-predictions.json --out score.json
```

既存出力は上書きしない。分割はデータセットと manifest の fingerprint を検証し、dev 全件以外の予測を拒否する。次工程では文字 n-gram＋LR と Ruri＋分類ヘッドを特徴量供給モデル、CatBoost・XGBoost・HGB を統合分類器として比較する。CRF・BiGRU・Transformer は独立した追加効果を比較する。

公開 Python API もデータセットと manifest を検証し、保存 fingerprint と再生成した正規 manifest の両方に一致する場合だけ dev を評価する。未知の基準モデル、非有限数、UTF-8 にできない Unicode を拒否する。付属の合成 fixture は署名の KEEP / EXCLUDE、判断保留、重要本文と装飾行を含む。装飾行に見える重要本文もあり、基準モデルが誤除外し得ることを検証する。

## Stage 2 特徴量

```sh
python -m eval.mail_preprocess features --dataset stage2.json --splits splits.json --mode dev --out dev-features
python -m eval.mail_preprocess features --dataset stage2.json --splits splits.json --mode oof --out oof-features
```

原文の句読点・改行で単位を作り、空白も含めて元の Unicode code point 範囲を覆う。単位は正解を見ずに生成する。targets.json は正解範囲との交差による構造・保持の非空白文字数と保守的な保持ターゲットを記録する。混在時 KEEP を優先し、KEEP がなく UNKNOWN を含む場合は UNKNOWN、既知 EXCLUDE のみは EXCLUDE、空白のみは null とする。

DEV は train で fit し train と dev を変換する。OOF は各 fold の train で別々に fit し、その validation のみを変換する。各出力ディレクトリの manifest.json に fit と transform の mail_id、データセット・分割・schema・統計 fingerprint、設定を記録する。dev/ または fold-0/〜fold-2/ には features.json（unit offset、dense、categorical、frequency、namespace ごとの疎な [語彙 index, TF-IDF]）、targets.json、schema.json、statistics.json、manifest.json がある。語彙はメール単位の文書頻度降順、同順位は文字列順で、既定は min_df=2、各 namespace の max_features=200000。IDF は log((1+学習メール数)/(1+メール文書頻度))+1、TF は単位内出現回数。送信者未知または未学習は sender_document=null。文字列特徴は NFKC、casefold、空白正規化後に算出し、生数字と型付き placeholder の n-gram を別々に保存する。規則は分類ラベルを強制しない。

OOF の fold ごとに語彙空間が異なるため疎な特徴量を直接結合しない。後続学習器は fold ごとに学習し、共通クラス順序の予測確率を OOF として集約する。calibration/test は今回使用しない。特徴量 artifact は原文由来の語彙・頻度を含み得るため、実データの artifact を公開可能と扱わない。

## Stage 3 作業中の学習評価

物理行単位の引用深度・行長、および電話番号 placeholder の修正を反映した特徴量 schema は version 2 とする。version 1 の schema をこの実装の transform に渡すことはできない。学習用ターゲットには非空白文字数と CRITICAL 文字数を含む。

`compare --dataset PATH --splits PATH --out DIR --seed 42 --backends hgb --ruri-model /local/snapshot --ruri-device cpu` は Nested OOF を実行する。Ruri 未指定は NOT_REQUESTED、指定時はローカルファイルのみ使用する。分類向け `トピック: `、モデル付属の平均 pooling と L2 正規化を利用し、入力は UNIT または対象・件名・前後最大２単位の CONTEXT、上限512 tokens。埋め込みは固定し、LR と MLP ヘッドは fold 内で個別に学習する。学習行の頻度は所属 component を除いて算出する。各 backend は数値特徴量の頻度あり・なし、文字 LR、Ruri CONTEXT LR、両方の OOF 確率を使う構成を比較する。`nested-plan.json` には fit と検証の範囲、列順序、学習器の設定を記録する。NaN の欠損 sentinel は型付き文字列表現で報告し、学習器の設定は変更しない。確率・指標の非有限値は拒否する。要求した backend が不足または失敗した場合も他の結果を保存し、終了コードは非0とする。合成データの結果をリリースやモデル採用の判定に用いない。

## Stage 3A の合成 pilot と依存関係

`python -m eval.mail_preprocess.pilot_dataset --out /tmp/mail-pilot --seed 42` は架空の400通、生成系列、重複監査、品質レポート、分割 manifest を生成する。文字4-shingle の Jaccard 0.85 以上と共通系列を推移的に統合し、生成後・学習前に構造・保持ラベル、fold のクラス、系列の分離を検証する。これは現在の raw text 境界の合成試験であり、MIME/HTML parser や実メールの品質測定ではない。文章はプログラムで生成されたため、実運用の文体・分布を代表する保証はない。

頻度は全体と component 別の差分で計算し、学習語彙を作ることなく従来の component 除外結果を再現する。語彙 lookup は同一の変更されない学習 schema の間で再利用し、異なる schema では作り直す。Ruri の設定・tokenizer・重みの hash と pooling を記録するが、独立した期待 hash がないため来歴は `UNVERIFIED_NO_INDEPENDENT_HASH_MANIFEST` とする。

## Stage 4A 系列分類

`python -m eval.mail_preprocess.sequence --dataset DATA --splits MANIFEST --ruri-model LOCAL_SNAPSHOT --out DIR --seed 42` は Ruri UNIT と既存 dense 特徴量を使い、Linear、Linear＋CRF、BiGRU、BiGRU＋CRF をそれぞれ outer OOF と dev で評価する。メールごとに系列を分け、未知・空白ラベルは CRF では両状態を許可し、非 CRF の損失から除く。標準化は各学習 fold のみで fit する。固定閾値と既存文字単位評価を使い、calibration/test は使用しない。CRF は周辺確率を行動へ変換する。結果は合成データの動作確認であり実メールでの品質を示さない。

## Stage T1 表形式分類の独立比較

`python -m eval.mail_preprocess.tabular_compare --dataset DATA --splits MANIFEST --out DIR --seed 42 --model T09` は既存の component 分割を維持して 3 outer OOF folds と Train→Dev を比較する。T01–T03 は廃止済みの LightGBM の既存設定・正則化・正則化＋改善特徴量、T04–T07 は CatBoost の既存設定・正則化・改善特徴量・native shape category、T08 は XGBoost、T09 は HGB、T10 は標準化＋LR、T11/T12 は TabICLv2 の既存／改善特徴量。T11/T12 には `--tabicl-model LOCAL_CHECKPOINT` が必要で、固定配布元 revision の期待 SHA-256 とサイズを照合してからモデルをロードする。自動 download は無効。

既存互換58列、改善69列、カテゴリ70列は独立 schema v1 とし、疎語彙は構築しない。頻度は学習範囲のみで計算し、学習行の分子・分母から所属 component を除外する。UNKNOWN／空白は教師あり学習に含めず、評価対象からは除外しない。固定閾値 0.1/0.9 と既存原文範囲指標を利用する。出力ディレクトリは上書き不可。成功時には schema、fold 証跡、OOF/Dev 予測、確率、比較レポートを保存する。失敗レポートの `overall_status` は PASS にならない。モデルごとの実行時間制限は呼出側が管理する。Calibration/Test は分割検証以外に使用しない。合成データの結果は技術検証に限定し、本番採用を意味しない。

### Mail 行分類モデルの R1 分割契約

各メールに train / dev / calibration / test の split を指定する。学習・特徴量統計・
MailShare・系列モデル・パラメータ選定には train だけを使う。evaluate は train 内 OOF と独立 dev を採点する。
batch 頻度評価と評価対象を使う校正は使用できない。train 内 OOF から得た policy は診断用である。
calibrate は独立 calibration のみを使用し、学習時の正規化本文・既知送信者と照合する。
外部 policy は mail-noise-policy-v2。1.01 は削除無効であり、確率が同点の行は一群として予算を計算する。
新規 train の既定は v4。ja / v4 の形態素特徴は固定値 -1 とし、辞書を起動しない。
独立意味評価のラベル・REVIEW・分割 manifest は別契約であり、正式接続は R2 の対象とする。

### HGB 行分類器の移行

train と evaluate の既定は scikit-learn の HistGradientBoostingClassifier (hgb)。
旧 LightGBM モデル、旧 policy は使用不可。新しい空の出力先で train を行い、独立 calibration で
再校正する。既存の評価 ID T01–T03 は再利用せず、旧方式は DEPENDENCY_UNAVAILABLE を返す。
T09 は別の表形式比較であり、行分類モデルの精度を代用しない。解析用比較では --backends hgb を指定する。
行分類の --models は hgb / catboost のみ。固定 --rounds とグループ交差検証を区別する。
HGB は行単位の自動検証分割を使わない。body 欠落または単一クラスの学習は不成立とする。
従来の8ラベル順のまま、学習に出現しなかった列の確率を0として扱う。
モデル形式 mail-hgb-v1 は hgb.joblib、ngram.joblib、meta.json と既存の任意部品からなる。
joblib の読込は任意コード実行を伴い得る。信頼済みの学習元と別管理の SHA256SUMS、
固定した実行環境の一致が必須。配布された不明なモデルや同梱の一覧は受け付けない。
本番の canonical 取込は引き続きモデル未使用。evidence では自動削除しない。
独立評価までは HGB を実際の削除判断に使わない。既存モデルを上書きしない。
