# bokiccio-poc

Bokiccio の automated ingestion を検証するための Python PoC / reference implementation 集です。
Gmail、EML、Google Drive、カード明細、電子書籍購入通知、証券取引通知、デビット通知、レシート OCR の検証コードを uv プロジェクトとして整理しています。

このリポジトリは最終的な Bokiccio 本体ではありません。検証済みの入力・抽出・変換挙動を保持し、Go 実装へ移植するための参照実装として扱います。

## Privacy-safe sample data

`config/` と `tests/` に含まれる勘定科目、加盟店、銘柄、支払方法、レシート内容は公開用の架空・匿名化データです。実際の口座、保有銘柄、購読先、会員番号、取引履歴、credential は含めません。OAuth client JSON、token、service account key、取得したメール・レシート画像・API cache はリポジトリ外で管理してください。

## Setup

```bash
uv sync
```

初回の `uv sync` で `uv.lock` が生成されます。依存関係を確定した後は `uv.lock` も version control に含める想定です。

Python は 3.11 以降を対象にし、`.python-version` では 3.13 を指定しています。

## Commands

```bash
uv run bokiccio-poc-gmail-export --help
uv run bokiccio-poc-eml-body --help
uv run bokiccio-poc-drive-download --help
uv run bokiccio-poc-jaccs-csv --help
uv run bokiccio-poc-check-jaccs --help
uv run bokiccio-poc-bookwalker-email --help
uv run bokiccio-poc-googleplay-email --help
uv run bokiccio-poc-matsui-email --help
uv run bokiccio-poc-mcdonalds-email --help
uv run bokiccio-poc-olive-email --help
uv run bokiccio-poc-receipt-ocr --help
```

各コマンドの詳細は `docs/` を参照してください。マクドナルドのモバイルオーダーについては [メール変換の説明書](docs/mcdonalds_email_to_txn.md) を参照してください。移植範囲と差分確認結果は [スクリプト移植一覧](docs/script_port_inventory.md) に記載しています。

## Google Colab

`colab/bokiccio_poc.ipynb` は、スマートフォンなどからレシート画像、JACCS CSV、Olive利用通知をアップロードしてtxnへ変換する実行用Notebookです。レシートモードではGoogle Cloudの認証とCloud Vision API、Vertex AI APIが必要です。

## Tests

外部 API を呼ばない単体テストは次で実行できます。

```bash
uv run python -m unittest discover -s tests -v
```

## Layout

```text
.
├── pyproject.toml
├── uv.lock                  # 初回 uv sync で生成
├── config/                 # PoC 用の勘定科目・変換設定
├── docs/
├── src/
│   └── bokiccio_poc/       # PoC 本体と CLI entry points
└── tests/
```

既定設定は checkout 直下の `config/` を参照します。特殊な配置で実行する場合は `BOKICCIO_POC_ROOT` でプロジェクトルートを明示できます。各 CLI の `--config` がある場合はそちらが優先です。

## License

Copyright 2026 Chihiro Kaneko.

Apache License 2.0 の下で利用できます。詳細は [LICENSE](LICENSE) を参照してください。
本ソフトウェアまたは派生物を配布する場合は、[NOTICE](NOTICE) に記載された帰属表示を保持してください。
