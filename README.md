# ai-dispatch

スマホからAIへ指示を投げるための受け渡しリポジトリ（**private推奨**）。

- `inbox/` : 指示JSONを置く（スマホ／PCどちらからでも）
- `outbox/` : Mac側ウォッチャーが報告（JSON＋Markdown）を書き戻す
- `dispatch.py` / `dispatch.config.json` : ディスパッチャ本体

## 指示の投げ方（スマホ）

1. GitHubアプリでこのリポジトリを開く
2. `inbox/_template.json` をコピーして `inbox/003-xxx.json` のような名前で新規作成
3. `agent`（claude / antigravity / copilot）、`project`、`prompt` を書き換えてコミット
4. Macが5分以内に拾って実行し、`outbox/003-xxx.md` に報告が戻る

IDはファイル名と `id` フィールドを揃えること。報告済みIDは再実行されない。
