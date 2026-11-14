# JACCSカードCSVツール

## 未入力取引の確認

JACCSから取得したCSVの利用明細を帳簿と照合します。

```console
uv run bokiccio-poc-check-jaccs /path/to/statement.csv --ledger txns
```

帳簿に対応する取引がない利用明細は `MISSING` として表示され、1件以上あれば終了コード1になります。

CSVに「お支払予定表」がある場合、予定日と `合計金額(円)` は通常利用明細と分離して表示します。

```text
PLANNED 2026-11-27 | JACCSカード引落予定 | 12,000 JPY | CSV line 7
```

予定は将来の支払情報であり、未入力のカード利用ではありません。このため帳簿照合、`missing` 件数、終了コード1の判定には含めません。SUMMARYの `planned` と `planned_amount` で予定件数と合計額を確認できます。

## txn変換

```console
uv run bokiccio-poc-jaccs-csv /path/to/statement.csv
```

txn変換は通常の利用明細だけを対象とします。「お支払予定表」は既に認識した分割購入の将来支払であり、新規費用ではないためtxnへ変換しません。
