"""Reproducible synthetic business-mail scenarios; never ingest real mail."""
import hashlib
import unicodedata
from .contracts import fingerprint

DOMAINS = {
 '営業':['提案資料の範囲を絞る','契約更新の可否を確認','見積の対象拠点を変更','訪問をオンラインへ切替','競合比較の資料を送付'],
 '購買':['部品の発注数量を訂正','代替仕入先の審査を依頼','納品条件の例外を確認','発注書の再送を依頼','検収後の支払条件を確認'],
 '経理':['請求書の税額差を確認','月次締切の延長を相談','経費精算の領収書を確認','振込予定日を修正','未入金の照合を依頼'],
 '法務':['契約の解除条項を確認','秘密保持期間の変更を相談','押印前の版を照合','権利帰属の文言を訂正','委託範囲の追記を依頼'],
 '顧客対応':['返品条件について回答','配送遅延をお詫び','操作方法の追加説明','交換品の手配を確認','問い合わせを担当部署へ引継'],
 'IT運用':['保守時間帯の変更を連絡','障害の復旧状況を報告','権限申請の不足情報を確認','監視通知の抑制を相談','バックアップ復元を依頼'],
 'ソフトウェア開発':['不具合の再現条件を共有','レビュー指摘の修正を依頼','公開日を延期','仕様変更の影響を確認','試験環境への反映を報告'],
 '人事':['面談予定を調整','勤怠入力の訂正を依頼','研修参加の可否を確認','入社手続きの期限を通知','休暇申請の取下げを確認'],
 '物流':['集荷場所の変更を依頼','荷物の破損を報告','配送先の受付時間を確認','返送便の手配を相談','積載数の差異を訂正'],
 '製造':['検査結果の再確認を依頼','製造工程の停止を報告','不良品の隔離を指示','部材の欠品を連絡','作業手順書の改訂を確認'],
 'プロジェクト管理':['会議の決定事項を共有','担当者の交代を連絡','課題の対応期限を調整','進捗報告の訂正を依頼','依存作業の完了を確認'],
 '稟議':['申請書の金額を訂正','承認経路の変更を相談','差戻し理由を確認','決裁前の資料差替を連絡','申請の取消を依頼'],
 '金融':['入金照合の不一致を報告','口座確認の手続きを案内','手数料の条件を確認','取引明細の再発行を依頼','支払期限の延長を相談'],
 '不動産':['内覧時間を調整','契約更新の条件を確認','設備点検を延期','鍵の受渡方法を相談','修繕見積の確認を依頼'],
 'EC':['注文商品の欠品を連絡','キャンセル受付を確認','配送日時の変更を案内','返金処理の状況を報告','商品情報の誤記を訂正'],
 '広報':['公開原稿の修正を依頼','掲載日を変更','取材日程を確認','画像利用の許諾を相談','配信内容の誤りを訂正'],
 '総務':['備品の追加手配を依頼','会議室の利用を取消','社内便の到着を確認','座席変更を案内','施設点検の予定を共有'],
 'セキュリティ':['不審な通知の確認を依頼','アクセス権の削除を報告','端末紛失時の連絡先を案内','パスワード再設定を指示','訓練の実施日を変更'],
 '経営':['予算案の前提を確認','経営会議の議題を変更','投資計画の再検討を依頼','方針の決定事項を共有','数値見通しの誤記を訂正'],
 '自動通知':['メンテナンス完了を通知','申請受付の完了を通知','処理失敗と再実行を案内','予定変更を自動通知','書類提出期限の接近を通知'],
}
HARD = ['短文・省略・口語','否定・二重否定・婉曲表現','承認・拒否・訂正・取消','挨拶と重要本文の混在','返信・引用・複数階層のthread','署名内の重要情報','免責文内の契約条件','未知企業・定型文','改行・全半角・特殊文字・HTML由来','長文・表・日英混在・複合難例']


def _record(mid, family, subject, segments):
    text=''; spans=[]
    for value, structure, retention, importance, acts, depth in segments:
        start=len(text);text+=value
        spans.append({'start':start,'end':len(text),'structure':structure,'retention':retention,'importance':importance,'speech_acts':acts,'quote_depth':depth})
    return {'mail_id':mid,'corpus_id':'pilot-synthetic','sender_group_id':'sender-'+family,'thread_group_id':'thread-'+family,'duplicate_group_id':family,'subject':subject,'text':text,'spans':spans}


def shingles(text):
    t=' '.join(unicodedata.normalize('NFKC', text).casefold().split())
    return {t[i:i+4] for i in range(max(1,len(t)-3))}


def duplicate_groups(records, families, threshold=.85):
    parent=list(range(len(records)))
    def root(x):
        while parent[x]!=x:
            parent[x]=parent[parent[x]];x=parent[x]
        return x
    def union(a,b): parent[root(a)]=root(b)
    seen={}
    for i,family in enumerate(families):
        if family in seen: union(i,seen[family])
        else: seen[family]=i
    grams=[shingles(r['text']) for r in records]; pairs=[]
    for i in range(len(records)):
        for j in range(i):
            a,b=grams[i],grams[j]
            if min(len(a),len(b)) < threshold * max(len(a),len(b)):continue
            if len(a & b)/len(a | b) >= threshold:
                union(i,j);pairs.append([records[j]['mail_id'],records[i]['mail_id']])
    groups={}
    for i,r in enumerate(records):groups.setdefault(root(i),[]).append(r['mail_id'])
    assignment={mid:'dup-'+fingerprint(sorted(ids))[:20] for ids in groups.values() for mid in ids}
    return assignment,pairs


def generate(seed=42):
    if type(seed) is not int: raise ValueError('seed must be integer')
    records=[];provenance=[];families=[]
    for domain,scenarios in DOMAINS.items():
        for action in scenarios:
            family='s'+hashlib.sha256((domain+'\0'+action).encode()).hexdigest()[:12]
            for kind in range(3):
                mid=f'p{len(records):03d}'
                pre=[('件名の件について\r\n','HEADER','EXCLUDE','NORMAL',[],0),('お世話になります。','SOCIAL','EXCLUDE','NORMAL',['GREETING'],0)]
                body=[f'{action}件につき、担当間で条件を確認してください。',f'{action}について、内容を確認し対応します。',f'{action}について、先ほどの連絡を訂正します。'][kind]
                acts=[['REQUEST'],['ACKNOWLEDGEMENT','COMMITMENT'],['CORRECTION']][kind]
                seg=pre+[(body,'CONTENT','KEEP','CRITICAL',acts,0),('\r\n---\r\n','SEPARATOR','EXCLUDE','NORMAL',[],0),('担当連絡先：内線999\r\n','SIGNATURE','KEEP','NORMAL',[],0),('社内連絡の扱いは確認中です。','LEGAL_FOOTER','UNKNOWN','UNKNOWN',None,None),('\r\n補足なし','OTHER','EXCLUDE','NORMAL',[],0)]
                records.append(_record(mid,family,domain+'の連絡',seg));families.append(family);provenance.append({'mail_id':mid,'domain':domain,'difficulty':None,'family':family,'seed':seed,'origin':'synthetic scenario'})
    contexts=['納期を金曜から月曜へ延期','予算の追加を保留','注文の一部を取消','明細の誤記を訂正','支払の条件を変更','受付場所を別棟へ移動','依頼の期限を延長','契約の更新を見送り','交換品の配送を手配','障害の復旧時刻を確認']
    for i,category in enumerate(HARD):
        for j,context in enumerate(contexts):
            family=f'h{i:02d}-{j:02d}';mid=f'p{len(records):03d}'
            alternatives=[f'了解。ただし{context}。',f'{context}しないわけではありません。',f'すみません、{context}します。',f'いつもありがとうございます。重要ですが{context}。',f'> 前回の件です。\r\n>> 要確認\r\n{context}します。',f'担当署名：緊急時は内線999、{context}。',f'免責：ただし合意条件として{context}。',f'架空部門からのお知らせ：{context}。',f'【連絡】\r\n&lt;重要&gt;　{context}！',f'項目 | 状況\r\nUPDATE | {context}。詳細は次回確認します。']
            structure='SIGNATURE' if i==5 else 'LEGAL_FOOTER' if i==6 else 'CONTENT'
            body = [('> 前回の件です。\r\n','CONTENT','KEEP','NORMAL',['REPORT'],1), ('>> 要確認\r\n','CONTENT','KEEP','NORMAL',['QUESTION'],2), (context+'します。','CONTENT','KEEP','CRITICAL',['REPORT'],0)] if i==4 else [(alternatives[i],structure,'KEEP','CRITICAL',['REPORT'],0)]
            seg=body+[('\r\n===\r\n','SEPARATOR','EXCLUDE','NORMAL',[],0),('担当：架空部署','SIGNATURE','EXCLUDE','NORMAL',[],0)]
            records.append(_record(mid,family,category,seg));families.append(family);provenance.append({'mail_id':mid,'domain':None,'difficulty':category,'family':family,'seed':seed,'origin':'synthetic hard scenario'})
    assigned,pairs=duplicate_groups(records,families)
    for r in records:r['duplicate_group_id']=assigned[r['mail_id']]
    data={'schema_version':1,'dataset_id':'mail-pilot-synthetic-v1','dataset_kind':'synthetic','annotation_policy_version':'pilot-v1','records':records}
    return data,{'seed':seed,'records':provenance},{'shingle_size':4,'threshold':.85,'near_pairs':pairs,'component_count':len(set(assigned.values()))}


def main():
    import argparse
    from pathlib import Path
    from .contracts import write_json
    from .pilot_validation import audit
    parser=argparse.ArgumentParser();parser.add_argument('--out',required=True);parser.add_argument('--seed',type=int,default=42);args=parser.parse_args()
    data,provenance,duplicates=generate(args.seed);quality,manifest=audit(data,provenance,duplicates,args.seed)
    out=Path(args.out);out.mkdir(exist_ok=False)
    for filename,value in [('pilot-dataset.json',data),('pilot-provenance.json',provenance),('duplicate-audit.json',duplicates),('pilot-quality-report.json',quality),('splits.json',manifest)]:write_json(out/filename,value)

if __name__=='__main__': main()
