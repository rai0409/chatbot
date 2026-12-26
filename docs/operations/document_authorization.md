# C2F2 隔離用文書サービス

通常アプリにはマウントしない。実在のユーザー、既存DB、既存の索引には接続しない。通常のアプリやCLIとこのサービスの索引・キャッシュ・秘密を共有しない。専用の開発環境で webapi.document_app.create_document_app() がログイン、callback、ログアウト、POST /chat、POST /chat/stream、POST /search、GET /chat/source と履歴の参照境界を組み立てる。公開管理APIはない。実サービスへの公開は保留。

|項目|C2F|C2F2の隔離経路|
|---|---|---|
|主体|合成台帳への直接注入|OIDCで検証した発行者と主体の組をHMACで参照。旧Cookieは401で再ログイン。APIキー・役割だけでは不可|
|所属|合成テナント|OIDCのテナント許可とPGの有効な所属の両方が必要|
|区分|合成許可集合|内部公開は所属者、制限は個別許可のみ。管理委任に閲覧権なし。外部・不明・非公開・未分類・削除・障害時は拒否|
|変更|メモリ内の世代交換|委任を検査し、テナントをロックして期待世代を照合。変更記録と権限を同時COMMIT。古い更新の再試行は拒否|
|取込|手入力ID|登録時にUUIDを発行。専用の取込で本文・メタデータを認証し、各索引世代をPGと照合。改名・再分割時だけ同じ登録を再利用し、別文書と再作成には新規発行|
|出力|合成の世代と照合|通常・SSEの送信直前にもPGで再判定。認可後の競合は残る。既送信分の回収不可|
|履歴とキャッシュ|未検証履歴は非表示|引き続き履歴の表示・文脈利用を停止し、保存済み履歴は削除しない。compatは検証済み証跡と主体・テナント・世代・許可集合によるキー分離、minimalはキャッシュ不使用|

## 専用試験

1. LinuxでPython 3.12、固定依存とPostgreSQL 16のローカルバイナリを用意した隔離コピーで実行する。HOMEとTMPDIRは空の専用領域。環境の継承を切り、.envなし、APP_ENV=development。QDRANT_PATHとVECTOR_BACKENDは未設定。
2. リポジトリ直下で OUT を新規の非公開絶対パスに設定し、bash integration/with_document_pg.sh python -m pytest -q integration/document_ledger_pg.py integration/document_http_pg.py -p no:cacheprovider --junitxml="$OUT/test.xml" を実行する。ランナーは新規initdb、専用Unixソケットの識別確認、scripts/sql/document_ledger.sql 適用、終了時の停止と作成元ディレクトリ除去を行う。初期委任はfixture限定。通常pytestの収集外で明示実行する。
3. 合成JWTとローカルJWKS、固定埋込みとモデル通信ダブルを使用する。署名検証、Cookie、認証依存、PG、ローカルQdrant、キーワード、回答処理、証跡は実装を通る。matrix.jsonl、minimal.jsonl、boundary.jsonl を確認する。時系列の原点は各試験の開始、commit_return はDBの確定応答を観測した時点。ネットワークやブラウザでの到達は測定しない。

OIDC_SESSION_SECRETの変更で主体参照が変わり、再設定が必要になる。DOCUMENT_INDEX_KEYは独立した高エントロピーの32バイト以上の値とし、変更時は再索引する。専用の取込処理で台帳の登録を確認し、信頼された管理元だけが登録ハンドルを渡す。同一コーパスは全取込処理で同じキーワードファイルとファイルロックを共有する。競合時は再読取り後に再試行する。PGの世代更新と索引の書込みは非原子的で、失敗時は旧行が拒否され再索引が必要になる。外部の権限同期、分散ロック、負荷試験、実運用への移行は未検証。
