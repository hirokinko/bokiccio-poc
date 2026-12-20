# Amazon Pay の請求通知メール変換

```bash
uv run bokiccio-poc-amazonpay-email
```

既定では `.tmp/gmail-amazonpay-export` を再帰走査し、`.tmp/AmazonPay-YYYYMMDD-HHMMSS.txn` に出力します。個別の EML またはディレクトリを引数で指定できます。出力先は `--output-dir` で変更できます。

日本語の「Amazon Pay ご請求内容のお知らせ」から、販売事業者、JST の処理日、請求額、カード、Amazon Pay 注文番号を読み取ります。支払完了の金額と請求額を照合し、通知の請求額を1取引として記帳します。実際の商品別内訳や税額は購入先の明細で確認できます。

既定ではメールの販売事業者名を取引名にし、`費用:未設定` と `負債:クレジットカード` を使います。繰り返し利用する販売事業者やカードは、`--config path/to/amazonpay.json` で指定するJSONに登録できます。次は架空の設定例です。各項目は省略できます。

```json
{
  "default_expense_account": "費用:未設定",
  "default_payment_account": "負債:クレジットカード",
  "merchant_rules": {
    "サンプル書店": {
      "transaction_name": "電子書籍購入",
      "expense_account": "費用:書籍"
    }
  },
  "payment_accounts": {
    "Visa **0000": "負債:クレジットカード:サンプルカード"
  }
}
```

販売事業者名はメール件名にある名前、カードはメールのマスク付き表記で指定します。実行単位で科目を指定する場合は `--expense-account` と `--payment-account` を使います。コマンド引数、販売事業者・カード別設定、既定科目の順で適用します。

1回の実行で、同じ Amazon Pay 注文番号と請求内容を持つメールを1取引にまとめます。注文番号が同じでも販売事業者、処理日時、請求額、カードが食い違う場合は、該当ファイルを表示して出力前に停止します。再実行時は取り込むメールに入力範囲を絞ってください。
