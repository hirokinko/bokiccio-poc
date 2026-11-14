# Google Play注文明細メールのtxn変換

GmailからエクスポートしたGoogle Playの日本語注文明細EMLを、Tacklerのtxnファイルへ変換します。Python標準ライブラリだけで動作します。

```console
uv run bokiccio-poc-googleplay-email
```

既定では `.tmp/gmail-googleplay-export` を再帰走査し、`.tmp/GooglePlay-YYYYMMDD-HHMMSS.txn` を新規作成します。特定の時間帯やファイルだけを処理する場合は入力を指定します。複数入力と `--output-dir` も指定できます。

```console
uv run bokiccio-poc-googleplay-email .tmp/gmail-googleplay-export/2026/11/13/00
uv run bokiccio-poc-googleplay-email path/to/purchase.eml path/to/other-export --output-dir path/to/output
```

注文日・商品名・価格・合計・内税・支払方法を本文から抽出します。日付にはメール受信日時ではなく本文のJST注文日時を使います。plain本文を優先し、`format=flowed` の文中折り返しも復元します。HTMLのみのEMLも処理できます。

サンプル漫画Aで50円（税込、内税5円）を購入した場合は次のように出力します。商品名と注文番号は照合用のコメントに残します。

```text
2026-11-13  'サンプル漫画A
    ; Google Play 注文番号: GPA.1111-2222-3333-44444 / Sample Comics A Inc.
    費用:電子書籍  50 JPY  ; 50コイン (サンプル漫画A-サンプルアプリ)
    費用:税金:消費税:税率10％  5 JPY
    費用:その他:内税  -5 JPY
    資産:決済口座  -50 JPY
```

商品価格は税込のまま記録し、税込額を維持しながら消費税を加算・内税調整を減算します。税額はメールの値を使い、推計しません。獲得Playポイントは仕訳に含めません。

サンプル漫画Bとサンプル漫画Cのサンプルメールは「消費税 ￥0 込み」です。この場合は消費税・内税調整の行を出力せず、商品代と支払口座だけを記録します。税額が0円であることと税額の記載がないことは区別し、税額が記載されていないメールはエラーにします。

```text
2026-11-09  'サンプル漫画B
    ; Google Play 注文番号: GPA.1111-2222-3333-44444 / Sample Comics B Inc.
    費用:電子書籍  500 JPY  ; 500マンガコイン (サンプル漫画B)
    資産:決済口座  -500 JPY
```

勘定は `config/googleplay_email_to_txn.json` で変更できます。別の設定は `--config path/to/config.json` で指定します。

- `payment_accounts`: メールに書かれた支払方法と相手口座の対応。初期値の `Visa-0000` は架空のカード番号で、`資産:決済口座` に対応します。実際の支払方法と口座に変更してください。
- `seller_rules`: 購入元の名前に完全一致する取引名と費用科目。下表の初期値を同じ注文の全商品に適用します。
- `transaction_name` / `default_expense_account`: 未登録の購入元に使用。初期値は `Google Play`・`費用:その他:使途不明金` です。
- `tax_account` / `included_tax_account`: 消費税と内税調整の勘定。初期値は税率10％の勘定です。

| メールの購入元 | 取引名 | 費用科目 |
| --- | --- | --- |
| Sample Comics A Inc. | サンプル漫画A | 費用:電子書籍 |
| Sample Comics B Inc. | サンプル漫画B | 費用:電子書籍 |
| Sample Comics C Inc. | サンプル漫画C | 費用:電子書籍 |

対象は送信元が `googleplay-noreply@google.com` で件名が `Google Play のご注文明細` から始まる日本語メールです。JPY・JSTの購入完了形式に対応します。返金・キャンセル、英語メール、複数支払手段、割引の別明細は対応範囲外です。

商品価格合計と注文合計の不一致、税額の範囲外、未知の支払方法、対象メールの欠落・未対応形式があれば終了コード2で停止し、txnを生成しません。対象メールが0件の場合も同様です。既存の出力ファイルは上書きしません。成功時は終了コード0と `SUMMARY` を表示します。

同じ実行で読み込んだ同じ注文番号は1件にまとめます。注文番号が同じで明細内容が違う場合はエラーにします。**既存帳簿や過去の実行結果との照合は行いません。** 再実行時は処理する入力範囲を指定し、生成されたtxnを確認して取り込んでください。

設定・説明書・テストの購入元と商品名は架空のサンプルです。実際の購入元・支払方法は個別の設定JSONで指定してください。
