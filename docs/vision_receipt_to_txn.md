# Cloud VisionレシートOCRからtxnへの変換

Google Cloud Vision APIのOCR原文とレシート画像をGeminiへ渡し、店舗、取引日、商品明細、費用科目、税、合計、支払方法を抽出してTackler txn形式へ変換します。帳簿へ直接追記しません。

## Google Cloudの準備

1. Google Cloudプロジェクトで請求先を設定し、Cloud Vision APIとVertex AI APIを有効化します。
2. ローカル開発ではApplication Default Credentialsを設定します。

```bash
gcloud auth application-default login
```

ADCを使わずサービスアカウントJSONを使う場合は、実行時に `--credentials` で指定できます。デスクトップOAuthクライアントJSONではなく、Vision APIを呼び出せるサービスアカウントJSONが必要です。

Google公式手順:

- <https://cloud.google.com/vision/docs/ocr>
- <https://cloud.google.com/docs/authentication/provide-credentials-adc>

## Python環境

```bash
uv sync
```

サードパーティパッケージはOCR用の `google-cloud-vision` と、Geminiハイブリッド抽出用の `google-genai` です。明細検証、設定、キャッシュ、txn生成、ファイル保存はPython標準ライブラリです。

## 実行

```bash
export GOOGLE_CLOUD_PROJECT="your-project-id"
export GOOGLE_CLOUD_LOCATION="global"

uv run bokiccio-poc-receipt-ocr \
  .tmp/IMG_20260808_083129.jpg \
  --output .tmp/receipt.txn
```

ディレクトリを指定すると、配下のJPEG、PNG、GIF、BMP、WEBP、ICOを再帰的に処理します。

```bash
uv run bokiccio-poc-receipt-ocr .tmp \
  --config config/receipt_ocr.json \
  --credentials /secure/path/vision-service-account.json \
  --ocr-cache .tmp/receipt-ocr-cache \
  --output .tmp/receipts.txn
```

`--output` を省略すると `.tmp/Receipts-YYYYMMDD-HHMMSS.txn` を作ります。既存ファイルは保護され、置換する場合だけ `--overwrite` を指定します。

OCR原文は画像のSHA-256を名前として `.tmp/receipt-ocr-cache` に保存されます。同じ画像はキャッシュから解析するため、Vision APIを再度呼びません。キャッシュを使わない場合は `--no-ocr-cache` を指定します。

## Gemini・Vision統合抽出

すべてのレシートで画像とVision OCR原文をGeminiへ同時に渡します。OCR原文だけをローカル解析するモードはありません。Google Gen AI SDKからVertex AI APIへ接続するため、Gemini用APIキーは使用しません。

```bash
export GOOGLE_CLOUD_PROJECT="your-project-id"
export GOOGLE_CLOUD_LOCATION="global"

uv run bokiccio-poc-receipt-ocr \
  .tmp/src-receipt/IMG_20260103_160802.jpg \
  --model gemini-3.5-flash-lite \
  --output .tmp/receipt-hybrid.txn
```

`--project` と `--location` でも指定できます。認証はローカルではADC、クラウドバッチでは実行サービスアカウントを使用します。`--credentials` のサービスアカウントJSONを指定した場合はVisionとVertex AIの両方へ使用します。

Gemini応答は既定で `.tmp/receipt-genai-cache` に保存されます。キャッシュは画像SHA-256、モデルID、プロンプト版、スキーマ版、費用科目候補が一致する場合だけ再利用されます。候補や説明、応答schemaを変更すると分類結果は再生成されます。無効化する場合は `--no-genai-cache` を指定します。

対応が確認できた割引を商品のposting金額へ相殺し、コメントに割引名と割引額を残します。対応商品を確認できない割引は独立した負額postingになります。

合計後にポイント充当がある場合は、`payment_adjustment_account` の負額postingとして出力します。たとえば合計1,100円、ポイント充当100円、電子決済A 1,000円なら、ポイントを `-100 JPY` として記録し、電子決済Aの貸方postingと1,000円で均衡させます。

商品合計・小計・税・実支払額の算術不一致が残っても、構造化データからtxnを組み立てられる場合は停止しません。最初の商品postingへ `WARN: ...` と理由を記録します。必須項目欠落、候補外科目、正数の割引などの構造エラーは引き続き停止します。

Geminiが税を内税として返していても、現在の外税だけでは合計に一致せず、全税額を小計へ加えると合計に一致する場合は外税へ補正します。`小計 = 合計` の内税レシートは補正しません。どちらの算術関係にも一致しない場合は、従来どおり `WARN` を残します。

各レシートの解析成功後に、それまでの成功txnを出力先へ原子的に反映します。後続レシートで構造エラーやAPIエラーが起きた場合も、成功分は出力先に残り、stderrへ `PARTIAL` が表示されます。`--overwrite` を指定しても、最初の成功レシートができるまでは既存出力を置換しません。

各取引の日付行直後には、元画像を追跡する取引レベルコメント `    ; source: <参照>` を出力します。ローカル画像は実行ディレクトリからの相対パス、GCS上の画像は `gs://...` URIをそのまま記録します。

各取引の最終postingにも金額を明示します。金額は先行して出力した商品・割引・税・内税相殺・支払調整postingの合計を打ち消す値なので、`WARN` がある取引でもtxn自体は均衡し、抽出値との不一致を確認できます。

## 勘定設定

`config/receipt_ocr.json` で商品費用科目の候補、税、内税相殺、既定貸方、支払方法ごとの貸方を変更できます。Geminiは `expense_account_candidates` に列挙した科目から商品ごとに一つ選びます。判断できない場合と独立割引には `expense_account` を使用します。

```json
{
  "version": 1,
  "expense_account": "費用:未設定",
  "expense_account_candidates": [
    {
      "account": "費用:食費:食材費",
      "description": "自炊に使う生鮮食品、調味料、主食、冷凍食品、加工食品"
    },
    {
      "account": "費用:食費:飲み物",
      "description": "水、お茶、コーヒー、清涼飲料、牛乳などの飲料"
    },
    {
      "account": "費用:未設定",
      "description": "商品名や用途から他の候補を十分に判断できない場合"
    }
  ],
  "payment_adjustment_account": "費用:その他:ポイント割引",
  "tax_accounts": {
    "8": "費用:税金:消費税:税率8％",
    "10": "費用:税金:消費税:税率10％"
  },
  "included_tax_offset_account": "費用:その他:内税",
  "default_credit_account": "資産:現金",
  "payment_rules": [
    {
      "patterns": ["電子決済A", "決済A"],
      "account": "資産:電子マネー:決済A"
    },
    {
      "patterns": ["デビット決済"],
      "account": "資産:決済口座"
    }
  ]
}
```

`payment_rules` はGeminiが抽出した支払方法との部分一致で上から順に評価されます。上のデビット決済ルールは `デビット決済` 系の表記に一致します。利用する口座が異なる場合は、このルールの `account` を変更してください。一致するルールがない場合は `default_credit_account` を使用します。

## 安全性と対象範囲

- OCRには密な文書向けの `document_text_detection` を使用します。
- 商品合計、小計、外税、合計、支払金額の算術不一致はtxn内の `WARN` として出力します。
- 必須項目欠落や候補外科目など、txnを安全に組み立てられない構造エラーでは停止します。
- 商品の費用科目は設定済み候補からGeminiが推定し、候補外の科目は出力しません。
- 現在は今回確認した一般的な日本語小売レシート配置を対象とします。未対応レイアウトは誤仕訳せずエラーにします。
- 画像は20MB以下に限ります。PDF・TIFFは複数ページ用APIが異なるため対象外です。
