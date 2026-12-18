# Security policy / セキュリティ報告

## Report a vulnerability privately

[Open a private vulnerability report](https://github.com/lamiana-works/LamMemory/security/advisories/new) if LamMemory exposes data unexpectedly, writes outside the intended location, or has another security issue. Please keep the details out of public issues and pull requests. Reports in English or Japanese are welcome.

Include the release tag or commit, operating system, Python and SQLite versions, what happened and who could be affected. If possible, give the shortest steps that reproduce the issue using a fresh database and invented records. The files in `demo/` are safe starting points. If a synthetic example would miss the problem, describe the behavior without attaching data.

Never attach a real session, database, search result, screenshot, tool argument or credential, even in a private report. The local index can contain private conversation text and file paths. If you accidentally publish a credential, revoke or rotate it immediately and remove the exposed material.

For ordinary bugs, use the [public bug form](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml) with synthetic data only.

## 脆弱性を非公開で報告する

意図しない情報の表示や指定先以外への書き込みなど、安全性に関わる問題は[非公開の報告フォーム](https://github.com/lamiana-works/LamMemory/security/advisories/new)へお願いします。公開のIssueやプルリクエストには詳細を書かないでください。日本語と英語で受け付けます。

バージョンまたはコミット、OS、PythonとSQLiteのバージョン、発生した現象、影響を受ける人やデータの範囲をお知らせください。再現には新しいDBと架空のデータを使ってください。`demo/` のサンプルも利用できます。架空のデータで再現できないときは、現象の説明だけで構いません。

DBには会話本文やファイルのパスが含まれます。非公開の報告でも、実際の会話ログ、DB、検索結果、画面の画像、ツールの引数、認証情報は添付しないでください。誤って認証情報を公開した場合は、すぐに失効または再発行し、公開した情報を削除してください。

通常の不具合は架空のデータだけを使って[公開の不具合報告フォーム](https://github.com/lamiana-works/LamMemory/issues/new?template=bug_report.yml)へお願いします。
