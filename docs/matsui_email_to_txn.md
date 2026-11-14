# 証券取引成立メールのtxn変換

Gmailから保存したEMLを再帰走査し、松井証券の件名 `【投資信託】取引成立のお知らせ` だけをtxnへ変換します。広告や積立予定メールは無視します。txnへ取り込んだメールは状態ファイルへ記録し、後続実行ではスキップします。Google APIやサードパーティパッケージは使用しません。

## 実行

入力を省略すると `.tmp/gmail-matsui-export`、出力先を省略すると `.tmp` を使います。

```console
uv run bokiccio-poc-matsui-email
```

入力と出力先を明示する場合:

```console
uv run bokiccio-poc-matsui-email .tmp/gmail-matsui-export \
  --config config/matsui_email_to_txn.json \
  --output-dir .tmp
```

出力名は `.tmp/Matsui-YYYYMMDD-HHMMSS.txn` です。同名ファイルが存在する場合は上書きせず終了します。

## 取り込み済みメールの管理

既定では出力先に `.matsui-email-to-txn-state.json` を作り、対象メールの `Message-ID` と生成txnを記録します。`Message-ID` がないメールはEML全体のSHA-256で識別します。入力EML自体は変更・移動しません。

別の状態ファイルを使う場合は `--state` を指定します。同じ状態ファイルを複数プロセスから同時に使うことはできません。

```console
uv run bokiccio-poc-matsui-email \
  --state /secure/path/matsui-email-state.json
```

txn作成中に処理が中断した場合、状態ファイルには保留情報が残ります。次回実行は新しいメールより先に同じtxnの作成または内容照合を行い、取り込み済み記録を完成させます。保留先に異なる内容のファイルがある場合は上書きせずエラーになります。

状態ファイルを削除・退避すると、それまでのメールは再び未処理として扱われます。txnと一緒にバックアップしてください。

## 導入前に取り込み済みのメール

状態ファイルがない最初の通常実行では、入力ディレクトリ内の全対象メールを新規txnへ変換します。既に帳簿へ反映済みのメールが入力に含まれる場合は、通常実行の前に一度だけ `--mark-existing` を指定してください。

```console
uv run bokiccio-poc-matsui-email .tmp/gmail-matsui-export \
  --output-dir .tmp \
  --mark-existing
```

この操作は対象メールをtxnへ変換せず、現在の対象メールを取り込み済みとして状態へ登録します。未取り込みメールまで指定すると後続実行でスキップされるため、対象を確認してから実行してください。

## 出力形式

取引成立日が同じ買付を一つの取引へまとめます。取引数量と受渡金額は、数量からJPYへの換算として出力します。

```text
2026-08-12  '証券取引
    資産:証券口座:投資信託:ファンドA  100 口 = 102 JPY
    資産:証券口座:買付余力
```

## 設定

`config/matsui_email_to_txn.json` で次を変更できます。

- `transaction_name`: txnの取引名
- `credit_account`: 最終postingの貸方口座
- `transaction_unit`: 数量の単位
- `currency`: 受渡金額の通貨
- `debit_accounts`: NISA・現金買付の銘柄名から借方口座への対応
- `additional_debit_accounts`: その他の口座区分・決済区分・銘柄名から借方口座への対応

`additional_debit_accounts` は次の形式です。

```json
{
  "account_type": "特定",
  "settlement_type": "ポイント",
  "fund_name": "Sample Fund A",
  "debit_account": "資産:証券口座:特定:投資信託:ファンドA"
}
```

口座区分、決済区分、銘柄名は全角・半角と連続空白を正規化して完全一致で照合します。新しい組み合わせがメールに現れた場合は、誤った口座へ入れないためエラーになります。確認後、NISA・現金の銘柄は `debit_accounts`、それ以外は `additional_debit_accounts` に対応を追加してください。

現在の既定設定はNISA・現金買付の架空銘柄5件と、特定・ポイント買付のサンプル1件に対応します。売却や設定にない取引条件は推測変換せずエラーになります。
