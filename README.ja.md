# LamMemory

[English](README.md) · [RC16のZIPを入手](https://github.com/lamiana-works/LamMemory/releases/download/v0.1.0-rc16/LamMemory-0.1.0-rc16-533c1e6.zip) · [リリース情報](https://github.com/lamiana-works/LamMemory/releases/tag/v0.1.0-rc16) · [MITライセンス](LICENSE)

**Claude CodeとCodexの会話を、自分のPCでまとめて検索できます。** 仕様を決めたときの相談と、後日その仕様を実装したときの報告を探し、発言の前後や元ファイルの行番号を確認できます。

LamMemoryはPythonで動くコマンドラインツールです。指定したフォルダのJSONLを読み、PC内にSQLiteの索引を作ります。モデル、APIキー、サーバー、追加のPythonパッケージは不要です。

## 架空の会話で試す

「商品一覧のキャッシュ期限が60秒になっている。どういう経緯で決まったのか」を調べてみます。付属のサンプルだけで試せます。

1. [ZIPをダウンロード](https://github.com/lamiana-works/LamMemory/releases/download/v0.1.0-rc16/LamMemory-0.1.0-rc16-533c1e6.zip)して展開し、`lam.py` があるフォルダでターミナルを開きます。
2. Python 3.10以上とFTS5のtrigramに対応したSQLiteを使います。必要に応じて、以下の `python` をWindowsでは `py -3`、Linuxでは `python3` に読み替えてください。
3. `demo.sqlite3` がまだ存在しないことを確認し、順番に実行します。

~~~sh
python lam.py --db demo.sqlite3 sync --claude demo/claude --codex demo/codex
python lam.py --db demo.sqlite3 recall "商品一覧"
python lam.py --db demo.sqlite3 show claude:cache:1 --context 1
python lam.py --db demo.sqlite3 search "Cache" --source codex
~~~

2行目の `recall` で「商品一覧」を探すと、「生ログ」に次の2件が出ます。サンプルにはメモがないため、「索引」は「該当なし」で正常です。

| 発言ID | 見つかる内容 |
| --- | --- |
| [`codex:shop:2`](demo/codex/rollout-shop.jsonl#L2) | 商品一覧のTTLを60秒に設定しました。Cache test passed. |
| [`claude:cache:1`](demo/claude/cache.jsonl#L1) | 商品一覧のキャッシュ期限は？ |

3行目の `show` で質問の前後を開くと、[次の返答](demo/claude/cache.jsonl#L2)に「価格の更新を反映するため、期限を60秒にします。」とあります。期限を設けた目的が分かります。60秒という数値を選んだ理由までは記録されていません。4行目ではCodexの発言に絞って検索できます。

## 自分の会話を検索する

**保管先は自分だけがアクセスできる場所を選んでください。** DB、SQLiteの付随ファイル、ターミナル出力には会話・パス・コード・認証情報が平文で残ることがあります。自動マスキングや暗号化はありません。Gitの管理下や共有・同期フォルダを避けてください。

下の例はCodexの指定フォルダ以下をすべて読みます。実行前に場所と範囲を確認してください。対象を絞ったフォルダも指定できます。Claude Codeだけなら `--claude ~/.claude/projects` に置き換え、両方なら2つの指定を並べます。パス先頭の `~` はホームフォルダを表します。

~~~sh
python lam.py --db ~/.lammemory/work.sqlite3 sync --codex ~/.codex/sessions
python lam.py --db ~/.lammemory/work.sqlite3 status
python lam.py --db ~/.lammemory/work.sqlite3 recall "Cache"
~~~

新しい会話を取り込むときは同じ `sync` を再実行します。毎回、コマンド名の**前**に同じ `--db` を付けてください。省略時の保存先は `~/.lammemory/index.sqlite3` です。元ファイルを削除しても取り込み済みの記録はDBに残ります。

[使い方の詳細](docs/USAGE.ja.md)にWindows・Linuxでの操作、メモの登録、会話の時系列表示、検索に出ない場合の確認方法、更新手順をまとめています。

## RC16でできることと制約

[**v0.1.0-rc16**](https://github.com/lamiana-works/LamMemory/releases/tag/v0.1.0-rc16) はプレリリースです。[互換性試験](https://github.com/lamiana-works/LamMemory/actions/runs/50376732858)ではWindows・UbuntuのPython 3.10、3.12、3.13の計6構成で各118件に合格しました。macOSは試験開始前にキャンセルされたため未検証です。

- 日本語の部分一致に対応した文字列検索です。ツールの呼び出し・結果と、Codexで親から継承した発言は通常検索から除きます。長い本文には[保存・検索範囲の上限](docs/USAGE.ja.md)があります。
- `recall` はメモと会話を検索し、`autoindex` は引用を抽出します。見つけた方針が今も有効かは、日付と元の発言で確認してください。
- 手動でコマンドを実行して使います。常時監視、会話の自動再開、別のAIへの自動送信、意味による検索はありません。
- RC16では配信を確認できた一部のCodexの非同期質問・通知も検索できます。照合条件や旧版の扱いは[互換性と変更履歴](docs/COMPATIBILITY.ja.md)に記載しています。

## 問い合わせと開発参加

[不具合の報告](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml)には架空の例だけを使ってください。[脆弱性は非公開で報告](SECURITY.md)できます。テスト手順や変更の提案方法は[開発参加ガイド](CONTRIBUTING.md)にあります。日本語・英語のどちらも歓迎します。
