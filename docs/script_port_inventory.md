# スクリプトの移植・追従一覧

移植元の `scripts/` にある11ツールを、既存のPythonパッケージと比較しました。import・設定パス・匿名サンプルだけの差分は機能差として扱っていません。

| ツール | 比較結果 | 今回の対応 |
| --- | --- | --- |
| Google Play EML→txn | 未移植 | モジュール、CLI、匿名設定、説明書、18テストを追加。plain/HTML、flowed、重複除外、内税・税額0円を含む。 |
| Gmail毎時抽出 | 機能差あり | 保存後のアーカイブ・既読化、modifyスコープ検証、保存済みメールへの状態変更再試行、集計を追従。 |
| JACCS共通処理 | 機能差あり | 支払予定表と利用明細の分離、日付の検証を追従。既存の匿名加盟店ルール・カード口座は維持。 |
| JACCS照合CLI | 機能差あり | PLANNED表示と予定額集計を追加。missing・終了コードには予定を含めない。 |
| JACCS txn変換CLI | CLI引数以外は同等 | 既存コードを維持。共通処理の更新によって支払予定をtxnに含めなくなることを回帰テストで確認。 |
| 松井証券 EML→txn | 機能差あり | 永続取り込み状態、排他、保留回復、mark-existing、取引条件別口座を追従。 |
| BOOK☆WALKER EML→txn | 設定パス以外は同等 | 既存のパッケージ対応と匿名設定を維持。 |
| Olive通知→txn | 設定パス以外は同等 | 変更なし。 |
| EML本文出力 | 同等 | 変更なし。 |
| Drive prefix download | 依存不足の案内とトークンパスだけ相違 | 移植先のuv案内・トークンパスが正しいため変更なし。 |
| レシートOCR→txn | 依存不足の案内と設定パスだけ相違 | 移植先のuv案内・匿名設定を維持。 |

## マクドナルドのモバイルオーダー

マクドナルドの注文確認 EML から商品明細、内税、請求額を抽出し、txn へ変換する CLI を追加しました。松井証券・BOOK☆WALKER・マクドナルドでメール識別処理を共用し、松井証券とマクドナルドでは txn 作成後の取り込み状態を記録します。[マクドナルドメール変換の説明書](mcdonalds_email_to_txn.md)

## ヨドバシ・ドット・コムと Amazon Pay

注文確認・請求通知の EML を Tackler txn へ変換します。同じ注文番号と明細を持つメールは1取引にまとめ、同じ番号で内容が異なる場合はエラーにします。[ヨドバシの利用手順](yodobashi_email_to_txn.md) · [Amazon Pay の利用手順](amazonpay_email_to_txn.md)

## 匿名化

- 実口座・支店は `資産:決済口座`、カード識別子は `Visa-0000`、追加設定の購入元は `Sample Comics A/B/C Inc.` に置き換えています。
- 銘柄は既存の `Sample Fund A`〜`Sample Fund E` を維持し、特定・ポイント買付の例も同じ架空銘柄を使います。
- 新しいテスト・説明書も匿名サンプルと架空の取引値を使います。Gmail送信元・対象件名などサービスの形式識別に必要な値は保持します。
- credentials、token、実EML、レシート、帳簿、API cache、実行状態は移植していません。

## 実行

```console
uv run bokiccio-poc-googleplay-email --help
uv run python -m unittest discover -s tests -v
```

サンプル設定は形式例です。実データを処理するときは、リポジトリ外の個別設定を `--config` で指定してください。

Gmail抽出は保存後にアーカイブ・既読化します。従来のreadonlyトークンから切り替える手順は [Gmail抽出の説明書](gmail_hourly_export.md) を参照してください。松井証券メールの既存取り込み状態を初期登録する手順は [証券メール変換の説明書](matsui_email_to_txn.md) にあります。
