# Google Driveプレフィックス指定ダウンロード

Google Driveの指定フォルダ直下から、ファイル名が指定プレフィックスで始まる通常ファイルを `.tmp` へダウンロードします。Drive上への書き込みは行いません。

## Google側の準備

1. 使用するGoogle CloudプロジェクトでGoogle Drive APIを有効化します。
2. OAuth同意画面へDrive読み取り専用スコープを追加します。
3. デスクトップアプリ用OAuthクライアントJSONを用意します。Gmail抽出で作成済みのクライアントJSONも再利用できます。

使用スコープは `https://www.googleapis.com/auth/drive.readonly` です。Gmail用トークンとはスコープが異なるため、Drive用トークンは別ファイルへ保存します。

Google公式手順:

- <https://developers.google.com/workspace/drive/api/quickstart/python>
- <https://developers.google.com/workspace/drive/api/guides/manage-downloads>

## Python環境

```bash
uv sync
```

Googleとの通信、OAuth、チャンクダウンロードだけに公式クライアントを使います。ファイル検索後の前方一致、パス検証、MD5・サイズ検証、原子的保存はPython標準ライブラリです。

## 実行

DriveのフォルダURLを使う例です。

```bash
uv run bokiccio-poc-drive-download \
  --folder 'https://drive.google.com/drive/folders/<folder-id>' \
  --prefix '明細_' \
  --credentials /secure/path/google-credentials.json
```

フォルダIDを直接 `--folder` に指定することもできます。出力先の既定値は `.tmp`、Driveトークンの既定値は `~/.config/bokiccio-poc/drive-token.json` です。初回だけブラウザで認可が開きます。

既存ファイルはスキップします。Drive側の内容で置き換える場合だけ `--overwrite` を指定します。

```bash
  --output .tmp \
  --token /secure/path/drive-token.json \
  --overwrite
```

## 対象範囲と注意点

- 指定フォルダの直下だけが対象で、子フォルダは再帰しません。
- プレフィックスは大文字小文字を区別します。
- ゴミ箱内のファイルは対象外です。
- 共有ドライブにも対応します。
- Google Docs、Sheets、Slidesなどはダウンロード形式を一意に決められないため、このスクリプトではエラーにします。必要なら用途に合わせたエクスポート形式を追加してください。
- Drive上に同じ名前の対象ファイルが複数ある場合や、ファイル名を安全なローカルパスへ写せない場合は、書き込み前に停止します。
- OAuthスコープを変更した場合はDrive用トークンを破棄して再認証してください。
