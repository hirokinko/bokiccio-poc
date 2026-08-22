# 証券取引成立メールのtxn変換

Gmailから保存したEMLを再帰走査し、松井証券の件名 `【投資信託】取引成立のお知らせ` だけをtxnへ変換します。広告や積立予定メールは無視します。Google APIやサードパーティパッケージは使用しません。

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

## 出力形式

取引成立日が同じ買付を一つの取引へまとめます。取引数量と受渡金額は、数量からJPYへの換算として出力します。

```text
2026-08-12  '証券取引
    資産:証券口座:投資信託:ファンドA  100 口 = 1000 JPY
    資産:証券口座:買付余力
```

## 設定

`config/matsui_email_to_txn.json` で次を変更できます。

- `transaction_name`: txnの取引名
- `credit_account`: 最終postingの貸方口座
- `transaction_unit`: 数量の単位
- `currency`: 受渡金額の通貨
- `debit_accounts`: メールの銘柄名から借方口座への対応

銘柄名は全角・半角と連続空白を正規化して完全一致で照合します。新しい銘柄がメールに現れた場合は、誤った口座へ入れないためエラーになります。確認後、`debit_accounts` に対応を追加してください。

現在の対象はNISA口座・現金決済の投資信託買付です。売却や他口座の取引は推測変換せずエラーになります。
