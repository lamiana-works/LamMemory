# LamMemoryの使い方

[日本語トップ](../README.ja.md) · [English](USAGE.md) · [互換性と変更履歴](COMPATIBILITY.ja.md)

## デモの結果を詳しく見る

最初に[トップの手順](../README.ja.md)でデモ用DBを作ります。以下はWindowsのPowerShellまたはLinuxのターミナルで、`lam.py` があるフォルダから実行します。隣にある `lammemory/` フォルダも必要です。各コマンドで同じPythonを使ってください。

~~~sh
python lam.py --db demo.sqlite3 status
python lam.py --db demo.sqlite3 search "Cache" --source codex --project shop --limit 5
python lam.py --db demo.sqlite3 show codex:shop:2 --context 1
python lam.py --db demo.sqlite3 spine codex:shop
~~~

- `status` はDBの場所、取り込んだセッションとイベントの件数、期間を表示します。新規デモは2セッション、4イベントです。うち1件はメタデータで、会話の発言は3件です。
- `search` は一致する発言を新しい順に表示します。例ではCodexのshop案件に絞っています。案件名が分からない場合は `--project shop` を外してください。
- `show` には `codex:shop:2` のような発言IDを渡します。保存した本文、元ファイルの場所と行番号、指定範囲の前後の抜粋を表示します。正確な文言は原文と照合してください。IDはDBごとに異なる場合があります。
- `spine` には**セッションID**を渡します。例では `codex:shop` です。`show` の先頭行で確認できます。時系列表示では一部の記録が省略され、本文も短くなることがあります。

## 決定をメモに残す

デモ用DBで次の例を一度実行すると、既存のセッションにメモが付きます。`entry add` は実行するたびに新しいメモを追加します。

~~~sh
python lam.py --db demo.sqlite3 entry add --kind decision --title "Cache TTL" --body "60 seconds" --session claude:cache
python lam.py --db demo.sqlite3 recall "Cache TTL"
~~~

メモは「索引」に、会話の一致箇所は「生ログ」に出ます。`#1` などのメモIDは `show` に渡せません。種別には決定の `decision` のほか、理由の `why`、却下した案の `rejected`、観察の `observation`、未確認の `unknown`、一般の `memo` があります。

`autoindex` は20イベントを超える会話から引用を抽出します。要約は生成しません。短いデモでは抽出0件で正常です。`reconcile` は20イベントを超える会話のうち、手動メモがないものを一覧にします。オプションは `python lam.py --help` や `python lam.py entry --help` で確認できます。

## 自分の会話を取り込む

次の例では**両方のフォルダの配下全体**を読みます。自分の環境で場所を確かめ、必要な方だけ指定するか、対象を絞った専用フォルダに置き換えてください。空白を含むパスは引用符で囲みます。DBと付随ファイルはプロジェクトの外に置き、自分だけが使える同期対象外の場所で管理してください。

~~~sh
python lam.py --db ~/.lammemory/work.sqlite3 sync --claude ~/.claude/projects --codex ~/.codex/sessions
python lam.py --db ~/.lammemory/work.sqlite3 search "Cache" --limit 10
~~~

Claude Codeは `*.jsonl`、Codexは `rollout-*.jsonl` が対象です。両者のフォルダを分け、同じ記録元で無関係なセッションのファイル名が重複する場合は別DBを使います。取り込みで元ファイルを書き換えることはありません。検索語やメモの本文がシェルの履歴に残る点にも注意してください。

## 更新と復旧

1. 新しい会話の後は同じ `sync` を実行します。サイズと更新日時が両方同じファイルは読み飛ばします。エラーで終了しても一部のファイルは取り込み済みの場合があります。警告と `status` を確認します。
2. セッションの更新時に古い自動引用が取り除かれます。必要なら同じDBで `autoindex` を再実行します。新規DBには以前の手動メモがないため、再構築する前に元DBとメモを保全してください。
3. 更新が保留されたら、元DBとログを残し、書き込みやコピーの完了を待ちます。壊れた行や同名ファイルを確認し、`--force` を検討する前に別の新規DBで結果を比較します。旧版を使っていた場合は[移行時の注意点](COMPATIBILITY.ja.md)も参照してください。

## 見つからないとき

- `status` でDBの場所を確認し、正しい記録元を指定して再同期します。絞り込みを外し、発言中の特徴的な語句をそのまま検索してください。実装の完了報告が見つかった場合は、コードやテストでも確認します。
- 3文字以上の会話検索では、対象イベントの先頭8,000文字までをtrigram索引で探します。2文字以下は保存本文を直接探すため、時間がかかる場合があります。保存本文は最大20,000文字で、ツール引数は4,000文字に制限される場合があります。ツールの呼び出しと結果は通常検索から除かれます。省略部分は原文で確認してください。
- SQLiteでFTS5やtrigramが見つからない場合は、次のメモリ上の動作確認を実行します。SQLiteのバージョンが表示され、エラーなく終了すれば利用できます。失敗した場合は両方に対応したPython環境で試してください。

~~~sh
python -c "import sqlite3; print(sqlite3.sqlite_version); sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(body, tokenize=trigram)')"
~~~

不具合の報告には[架空の再現例](../CONTRIBUTING.md)だけを使い、実ログや自分の検索結果は共有しないでください。
