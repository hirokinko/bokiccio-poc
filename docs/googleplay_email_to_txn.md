# Google Play 注文明細のtxn変換

Google Playの日本語注文明細EMLを再帰走査し、Tacklerのtxnファイルへ変換します。通常購入・月額定期購入の更新・Playポイントからクレジットへの交換に対応し、外部APIは呼び出しません。

## 実行

```console
uv run bokiccio-poc-googleplay-email /path/to/googleplay-export \
  --config /path/to/local-googleplay-config.json \
  --output-dir .tmp
```

入力の既定値は `.tmp/gmail-googleplay-export`、設定は `config/googleplay_email_to_txn.json`、出力先は `.tmp` です。複数のEMLファイル・ディレクトリを指定できます。出力名は `GooglePlay-YYYYMMDD-HHMMSS.txn` で、同名ファイルは上書きしません。

同梱設定・テスト・以下の出力例の購入元、商品、カード番号、口座は架空データです。実際に利用する際はメール記載の支払方法・購入元に合わせた設定をリポジトリ外で作成し、`--config` で指定してください。`BOKICCIO_POC_ROOT` による既定設定のルート指定も他のCLIと共通です。

## 月額定期購入の更新

本文に「からの定期購入が更新されました。」と記載され、商品価格と合計が `￥640/月`、商品欄の後に「定期購入の自動更新」の行がある形式を処理します。注文日の後の「お客様のアカウント」欄は任意です。メールのJST注文日時を使い、その更新の請求額を1件の購入として記帳します。年額など月額以外の周期、返金・キャンセル、将来の請求の生成は対象外です。

```text
2026-11-21  'Google Play
    ; Google Play 注文番号: GPA.1111-2222-3333-44444..55 / Sample Subscription LLC
    費用:その他:使途不明金  640 JPY  ; Sample Premium Monthly (Sample Health)
    費用:税金:消費税:税率10％  58 JPY
    費用:その他:内税  -58 JPY
    資産:銀行口座:サンプル銀行:普通預金  -640 JPY
```

商品価格は税込のまま記録し、消費税と内税調整を併記します。税額はメールの記載値を使い、0円の場合は税・内税調整の行を省略します。税額の記載がないメールはエラーです。

## 設定

- `payment_accounts`: メール記載の支払方法と勘定科目の対応。未知の方法はエラーになります。
- `payment_priority`: 支払行の出力順。登録済みの方法だけを指定できます。支払金額の推計には使用しません。
- `seller_rules`: 購入元の名前と、`transaction_name`・`expense_account` の対応。通常購入と定期購入に共通です。
- `transaction_name` / `default_expense_account`: 購入元が未登録の場合の取引名・費用科目。
- `tax_account` / `included_tax_account`: 消費税・内税調整の科目。
- `point_exchange`: ポイント交換の `transaction_name`・`credit_account`・`offset_account`。設定を省略すると交換メールはエラーになります。

例えば、架空の定期購入を専用科目にする場合は `seller_rules` に次を追加します。

```json
"Sample Subscription LLC": {
  "transaction_name": "サンプル定期購入",
  "expense_account": "費用:サービス:定期購入"
}
```

Google Play残高とカードの併用払いは、`Google Play における残高: ￥100 Visa-0001: ￥540` のように各方法の金額が明記された形式に対応します。内訳の合計が注文合計と一致することを確認します。単独の支払方法名だけの場合は注文合計を支払額にします。

ポイント交換は「Google Play ポイントを利用して、Play クレジットを獲得しました。」と `GPP.` 注文番号がある形式を対象とし、クレジット残高を増やして相手科目にポイント割引を記録します。後の購入でクレジットを使う際は残高を減らします。獲得ポイントは仕訳に含めず、期限切れの自動消込やポイント数量の残高管理も行いません。

## 入力検証と重複

送信元が `googleplay-noreply@google.com`、件名が `Google Play のご注文明細` から始まるメールを対象とします。plain本文を優先し、`format=flowed` の折り返しを復元します。HTMLのみのメールも処理できます。

同じ実行の同じ注文番号は1件にまとめます。定期購入の `..55` などの更新接尾辞も注文番号の一部として保存し、異なる接尾辞は別取引にします。同一注文で明細が異なる場合はエラーです。

対象メールが0件、不完全・未対応の明細、金額・税額の不整合、未知の支払方法があれば終了コード2で停止し、txnは生成しません。成功時は終了コード0と `SUMMARY` を表示します。既存帳簿・過去の出力との重複照合は行わないため、入力範囲と出力を確認してから取り込んでください。
