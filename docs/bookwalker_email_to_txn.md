# BOOK☆WALKER購入メールのtxn変換

Gmailなどから保存したBOOK☆WALKERの購入確定EMLを、Tacklerのtxnファイルへ変換します。Google APIやサードパーティパッケージは使用しません。

```console
uv run bokiccio-poc-bookwalker-email
```

既定では `.tmp/gmail-bookwalker-export` を再帰走査し、`.tmp/Bookwalker-YYYYMMDD-HHMMSS.txn` を新規作成します。入力や出力先を変える場合は次のように指定します。

```console
uv run bokiccio-poc-bookwalker-email path/to/export \
  --config config/bookwalker_email_to_txn.json \
  --output-dir path/to/output
```

勘定科目、支払方法別の相手口座、商品名による任意の分類規則は `config/bookwalker_email_to_txn.json` で変更できます。配布設定の `title_rules` は空です。分類する場合は規則を上から並べ、商品名が `starts_with` のいずれかで始まる最初の規則を使用します。一致しない商品には `default_expense_account` を使います。

```json
{
  "starts_with": ["定期刊行物A"],
  "account": "費用:定期購入:電子書籍",
  "display_name": "定期刊行物A"
}
```

スクリプトは商品価格・税・コイン・支払合計の整合性を検証します。未知の支払方法や不完全な対象メールはtxnを生成せずエラー終了します。既存txnへの追記や重複照合は行いません。

支払方法に対応する最終postingにも、メールの支払合計を負数で明示します。配布設定の勘定科目は例示用です。利用する帳簿に合わせて変更してください。

クレジットカードで支払った明細に決済日時がなく、購入日時が記載されている場合は、購入日時で記帳し、取引に「デポジットの可能性あり（購入日時で記録）」とコメントを付けます。支払額や勘定科目は通常のカード払いと同じ処理で出力します。
