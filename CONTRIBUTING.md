# Contributing to LamMemory

[English guide](docs/USAGE.md) · [日本語ガイド](docs/USAGE.ja.md) · [Security / 脆弱性の報告](SECURITY.md)

## Report a problem

Use the [bug form](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml) for ordinary bugs. English and Japanese are welcome. Include the tag or commit, OS, Python and SQLite versions, the smallest steps to reproduce the behavior, the expected result and what actually happened.

Start with a fresh database and invented JSONL like the files in [demo](demo/). **Never post real conversations, databases, credentials, screenshots or output from your own index.** Report suspected vulnerabilities [privately](SECURITY.md).

## Propose a change

Keep one change per pull request. Describe the behavior before and after, list the commands you ran and mention any environments you could not test. For a parser or search change, include a minimal synthetic fixture and a regression test. Check the staged diff for private paths or data. For CLI changes, update both languages.

Run the local suite from the repository root with Python 3.10+ and SQLite FTS5 trigram support.

~~~sh
python -B -m unittest discover -s tests -v
~~~

## 日本語で参加する

通常の問題は[不具合フォーム](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml)へ。版またはコミット、OS、PythonとSQLiteのバージョン、再現手順、期待した動作と実際の動作を書いてください。日本語・英語のどちらも歓迎します。

[デモ](demo/)のような架空のJSONLと新規DBを使ってください。**実際の会話、DB、認証情報、画面画像、個人の索引の出力は掲載しないでください。** 脆弱性の疑いは[非公開で報告](SECURITY.md)します。

プルリクエストは変更点を一つに絞り、変更前後の動作、実行したコマンド、未検証の環境を記載してください。取り込みや検索の変更には架空の最小例と回帰テストを添えます。CLIの変更時は日英の説明を更新し、提出前に差分に個人のパスやデータがないか確認します。

テストにはPython 3.10以上とFTS5のtrigramに対応したSQLiteを使用します。リポジトリの先頭フォルダで上のコマンドを実行してください。
