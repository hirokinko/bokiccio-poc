# マクドナルドのモバイルオーダー確認メールの txn 変換

```bash
uv run bokiccio-poc-mcdonalds-email /path/to/gmail-mcdonalds-export
```

入力には個別の EML ファイルまたは再帰走査するディレクトリを指定できます。省略時は `.tmp/gmail-mcdonalds-export` を走査します。対象は `noreply@nsp.mdj.jp` からの件名「【モバイルオーダー】ご注文ありがとうございます」です。

注文日、店舗名、商品ごとの税込額、税率別の内税、請求額を読み取り、1通につき1取引を `.tmp/McDonalds-YYYYMMDD-HHMMSS.txn` に出力します。商品小計と請求額、および税率別対象額と合計を照合し、矛盾がある場合はその実行分の出力を停止します。

既定の勘定科目はサンプルの `費用:食費:外食` と `資産:決済口座` です。実際に記帳する口座は `--expense-account` と `--payment-account` で指定できます。出力先は `--output-dir` で変更できます。

## 処理済みメール

txn の出力に成功したメールは、出力先の `.mcdonalds-email-to-txn-state.json` に記録します。松井証券と BOOK☆WALKER と共通の処理で `Message-ID` を優先し、ヘッダーが空の場合は EML 全体の SHA-256 を識別子として使います。次回実行時は記録済みのメールをスキップし、出力途中で中断した場合は保留中の txn を復旧します。複数の出力先で状態を引き継ぐ場合は同じ状態ファイルを `--state` で指定します。
