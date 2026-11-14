# Gmailラベル別・毎時メール抽出、アーカイブ、既読化

指定ラベルを持つメールを、受信時刻（Gmail APIの `internalDate`）で1時間ごとに分け、`.eml` とJSONへ保存します。両ファイルを保存したメールは、Gmailから削除せず `INBOX` と `UNREAD` ラベルを外してアーカイブ・既読化します。

## 1. Google側の準備

1. Google CloudプロジェクトでGmail APIを有効化します。
2. OAuth同意画面を構成します。
   - Gmail APIのスコープとして `https://www.googleapis.com/auth/gmail.modify` を許可します。
3. 「デスクトップアプリ」のOAuthクライアントを作成し、クライアントJSONをダウンロードします。
4. クライアントJSONと抽出先は、このリポジトリの外に保存してください。

Google公式手順: <https://developers.google.com/workspace/gmail/api/quickstart/python>

## 2. Python環境

```bash
uv sync
```

Google関連だけ次の公式クライアントを使用します。

- `google-api-python-client`
- `google-auth-httplib2`
- `google-auth-oauthlib`

時刻処理、JSON、base64url復元、ファイル保存、状態管理はPython標準ライブラリです。

## 3. 初回実行

開始日時は正時で指定します。初回のみブラウザでOAuth認証が開き、Gmailの読み取りと変更を許可します。

```bash
uv run bokiccio-poc-gmail-export \
  --label '対象ラベル' \
  --credentials /secure/path/gmail-credentials.json \
  --token /secure/path/gmail-token.json \
  --output /secure/path/gmail-export \
  --timezone Asia/Tokyo \
  --since 2026-08-08T00:00:00+09:00
```

追加条件が必要なら、Gmail検索構文を渡せます。

```bash
  --query 'from:example@example.com has:attachment'
```

## 4. 毎時実行

初回成功後は `--since` を外します。毎時5分に実行するcron例です。

```cron
5 * * * * cd /path/to/bokiccio-poc && /absolute/path/uv run bokiccio-poc-gmail-export --label '対象ラベル' --credentials /secure/path/gmail-credentials.json --token /secure/path/gmail-token.json --output /secure/path/gmail-export --timezone Asia/Tokyo >> /secure/path/gmail-export.log 2>&1
```

状態ファイルは既定で `OUTPUT/.gmail-hourly-state.json` に作られます。各時間窓が完全に成功した後だけ次の開始時刻へ進みます。
同じ状態ファイルを使う処理が既に動作中の場合、後から起動したプロセスは排他ロックで停止します。

## 5. 出力

```text
OUTPUT/
└── 2026/08/08/10/
    ├── <message-id>.eml
    ├── <message-id>.json
    └── manifest.json
```

同じ窓を再実行しても、`.eml` とJSONが揃っているメッセージは再取得しません。
ただし、保存後にGmailの状態変更だけが失敗したケースから回復できるよう、アーカイブ・既読化要求は再実行します。
`manifest.json` と実行ログの `archived` には、アーカイブ・既読化要求が成功したメッセージが記録されます。

## OAuthスコープ変更時の移行

以前の `gmail.readonly` トークンはアーカイブ・既読化には使用できません。更新後の初回実行前にcronを停止し、`--token` で指定している既存トークンを安全な場所へ移動してから手動で実行してください。新しいトークンがない状態で起動すると、ブラウザで `gmail.modify` の再認証が始まります。既に `gmail.modify` で認証済みの場合、既読化の追加に伴う再認証は不要です。

旧トークンを残したまま実行した場合、スクリプトは権限不足を検出してトークンの場所を示し、Gmail APIへアクセスする前に停止します。再認証と動作確認が完了してからcronを再開してください。

## 6. EML本文のテキスト化

保存済みの `.eml` を再帰的に探し、MIMEと文字コードをデコードしてメール単位のUTF-8テキストへ変換できます。添付は除外し、`text/plain` を優先します。plain本文がない場合はHTML本文を可読テキストに変換します。

```bash
uv run bokiccio-poc-eml-body /secure/path/gmail-export
```

出力先の既定値は `.tmp`、タイムゾーンの既定値は `Asia/Tokyo` です。変更する場合は `--output` と `--timezone` を指定します。

```text
.tmp/
└── 2026080810/
    └── <message-id>.txt
```

受信時刻は同名の隣接JSONにある `received_at` を優先し、なければメールの `Date` ヘッダー、さらにない場合は `.eml` の更新日時を使います。この変換処理はPython標準ライブラリだけで動作します。

## 7. Oliveデビット通知のtxn化

テキスト化したメールからOliveフレキシブルペイのデビットモード通知だけを抽出し、Tackler txn形式へ変換します。

```bash
uv run bokiccio-poc-olive-email .tmp
```

入力と出力を省略した場合も `.tmp` を使います。出力ファイルは実行時刻に応じて `.tmp/Olive-YYYYMMDD-HHMMSS.txn` となります。Oliveのクレジットモード通知と無関係なメールは無視します。

既定の勘定科目は `config/olive_accounts.json` で変更できます。

```json
{
  "version": 1,
  "debit_account": "費用:未設定",
  "credit_account": "資産:決済口座"
}
```

別の設定を使う場合は `--config`、別の出力ディレクトリを使う場合は `--output-dir` を指定します。この処理もPython標準ライブラリだけで動作し、帳簿へ直接追記しません。

## 注意点

- ラベル名は完全一致です。ラベルIDも指定できます。
- Gmail検索は日付で候補を広めに取得し、`internalDate` で1時間窓を厳密に判定します。
- 後から過去メールへラベルを付けたケースは対象外です。必要ならGmail History APIを使う拡張が必要です。
- OAuthスコープを変更した場合は、既存トークンを退避または破棄して再認証してください。
- アーカイブと既読化はメッセージ単位です。同じスレッド内でも抽出対象外のメールは変更しません。
- ローカル保存またはアーカイブ・既読化に失敗した時間窓では状態ファイルを進めません。
