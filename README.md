# CCM — Discord管理Bot一式（ステージBot ＋ 個人チャンネル管理Bot）

コミュニティサーバー向けに2つの独立したDiscord Bot（`discord.py` / Python 3.10+）を運用するリポジトリです。  
両Botは**別プロセス・別トークン**で動作し、互いに依存しません（最小権限で動作し、`Administrator` 権限は不要です）。

| Bot | ディレクトリ | 主な役割 |
| --- | --- | --- |
| 一時ステージBot | `stage_bot/` | 指定ボイスチャンネルへの参加で一時ステージを自動作成し、コントロールパネル・パスワード/チケット招待・サブ管理者・配信告知・ログDLを提供 |
| 個人チャンネル管理Bot | `channel_manager/` | オンボーディング→個人チャンネル作成・一覧管理・退出時アーカイブ/30日自動削除・審査付き招待・自動TL/日報ガチャ・おみくじExcel出力・`/update` 更新を提供 |

---

## ディレクトリ構成

```text
CCM/
├── AGENTS.md                         # 開発・修正時の確認事項
├── README.md
├── requirements.txt                  # 実行時依存（discord.py / python-dotenv / openpyxl）
├── requirements-dev.txt              # 開発・テスト依存（pytest / pytest-asyncio）
├── .github/workflows/tests.yml       # Linux CI（Python 3.11 / 3.13）
├── deploy/systemd/
│   ├── ccm-bot.service               # 個人チャンネル管理Bot用 systemd ユーザーサービス
│   ├── ccm-stage-bot.service         # ステージBot用 systemd ユーザーサービス
│   └── ccm-update.service            # 両Bot更新用 oneshot サービス
├── scripts/
│   └── update.sh                     # Raspberry Pi 更新スクリプト（リポジトリ外へコピーして使用）
├── stage_bot/
│   ├── bot.py                        # エントリーポイント（stage_bot/ 内から実行）
│   ├── bot_core.py                   # 環境変数・Intents・ロギング・所有者DM通知
│   ├── storage.py                    # guild_config / temp_channels / presets のatomic JSON永続化
│   ├── operations.py                 # ステージ削除・公開切替・ブロック判定・参加権限補正
│   ├── stage_context.py              # UI対象ステージ固定・作成者/サブ管理者認可・共通エラー捕捉
│   ├── utils.py                      # ログ生成・英数字チケット生成・URL検証/プラットフォーム判別
│   ├── views.py                      # コントロールパネル・簡易パネル・招待/配信告知/リアクションUI
│   ├── commands.py                   # スラッシュコマンド定義
│   ├── events.py                     # VC参加トリガー・入室確認後スピーカー招待・コマンド同期リトライ
│   ├── .env.example
│   └── data/                         # 実行時に自動生成（Git管理外）
│       ├── guild_config.json
│       ├── temp_channels.json
│       ├── presets.json
│       └── bot_errors.log
├── channel_manager/
│   ├── bot.py                        # エントリーポイント（channel_manager/ 内から実行）
│   ├── bot_core.py                   # 環境変数・Intents・ロギング・管理者DM通知
│   ├── storage.py                    # channel_data / hidden_channels / kept_channels / invite_requests の永続化
│   ├── onboarding.py                 # 入室完了案内・ようこそチャンネル自動削除
│   ├── invitations.py                # 審査付き招待の状態機械・単回POST API
│   ├── timeline.py                   # TL収集・カテゴリ境界・閲覧権限判定・カード生成
│   ├── timeline_commands.py          # /tl_* /diary_gacha /reaction_search と定期配信タスク
│   ├── timeline_settings.json        # TL・ガチャ設定
│   ├── omikuji.py                    # おみくじ候補収集・Excel生成（数式インジェクション対策済）
│   ├── omikuji_commands.py           # /omikuji_export コマンド
│   ├── updater.py                    # systemd ccm-update.service 起動委譲
│   ├── utils.py                      # 個人チャンネル作成/復元/非表示・📌チャンネル一覧更新
│   ├── views.py                      # オンボーディング・招待審査・退出・リセット・自己削除UI
│   ├── commands.py                   # スラッシュコマンド定義
│   ├── events.py                     # 参加/退出イベント・一覧自動更新・30日自動削除・コマンド同期リトライ
│   ├── .env.example
│   ├── channel_data.json             # メンバー↔チャンネル紐付け（実行時生成・Git管理外）
│   ├── hidden_channels.json          # 非表示チャンネル保持期限（実行時生成・Git管理外）
│   ├── kept_channels.json            # /leave「そのまま残す」公開アーカイブ記録（実行時生成・Git管理外）
│   ├── invite_requests.json          # 招待審査・発行記録（実行時生成・Git管理外）
│   ├── bot_errors.log                # エラーログ（実行時生成・Git管理外）
│   └── data/
│       └── timeline_state.json       # TL配信状態・再紹介除外履歴（実行時生成・Git管理外）
└── tests/                            # pytest 回帰・セキュリティテスト一式（本番Discord非接続）
```

> 各Botの `bot.py` は同一ディレクトリ内のモジュールをトップレベルimportします。手動起動時は必ず各ディレクトリへ `cd` してから実行してください。

---

## セットアップ手順

### 1. Discord Developer Portal で2つのアプリを作成

**必ず別々のアプリケーション（別トークン）として作成してください。** 1つのBotアカウントを2プロセスで共有するとスラッシュコマンドが競合します。

1. [Discord Developer Portal](https://discord.com/developers/applications) で2つのアプリを作成し、各「Bot」タブでトークンを取得
2. **Privileged Gateway Intents** を有効化：
   - **ステージBot（`stage_bot/`）**: **MESSAGE CONTENT INTENT**（終了時のチャットログダウンロードで使用）
   - **個人チャンネル管理Bot（`channel_manager/`）**: **SERVER MEMBERS INTENT** と **MESSAGE CONTENT INTENT**
3. エラー通知先：
   - ステージBotは Developer Portal 上の**アプリケーション所有者**へ自動DM
   - 個人チャンネル管理Botは `.env` の `ADMIN_ID` へ自動DM

### 2. サーバーへ招待（最小権限）

「OAuth2 > URL Generator」で `bot` と `applications.commands` を選択し、以下の権限で招待します。

#### ステージBot（`stage_bot/`）
- View Channels（チャンネルを見る）
- Manage Channels（チャンネルの管理）
- Manage Roles（ロールの管理 ※一時ステージの権限上書きに使用）
- Send Messages（メッセージを送信）
- Embed Links（埋め込みリンク）
- Read Message History（メッセージ履歴を読む）
- Connect（接続）
- Video / Stream（WEBカメラ・画面共有）
- Move Members（メンバーを移動）
- Mute Members（メンバーをミュート ※スピーカー設定に使用）
- Request to Speak（発言をリクエスト）

Permissions Integer: **`4585508368`**

> ステージチャンネルの作成には、対象Discordサーバーで **コミュニティ機能** が有効である必要があります。

#### 個人チャンネル管理Bot（`channel_manager/`）
- Create Instant Invite（招待を作成 ※`/invite` に使用）
- Kick Members（メンバーをキック ※`/leave` に使用）
- View Channels（チャンネルを見る）
- Manage Channels（チャンネルの管理）
- Manage Roles（ロールの管理）
- Send Messages（メッセージを送信）
- Embed Links（埋め込みリンク）
- Manage Messages（メッセージの管理）
- Read Message History（メッセージ履歴を読む）
- （任意）Mention Everyone（`@everyone` メンション ※`/tl_notify mode:once` を使う場合のみ）

Permissions Integer: **`268528659`**（Mention Everyone を含める場合は **`268659731`**）

### 3. 環境構築と `.env` 設定

Python 3.10 以上を使用します。依存パッケージはリポジトリ直下の `requirements.txt` に統一されています。

```bash
git clone https://github.com/MonoV0/CCM.git
cd CCM
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

cp stage_bot/.env.example stage_bot/.env
cp channel_manager/.env.example channel_manager/.env
chmod 600 stage_bot/.env channel_manager/.env
```

```env
# stage_bot/.env
DISCORD_TOKEN=ステージBotのトークン
```

```env
# channel_manager/.env
CHANNEL_MANAGER_TOKEN=個人チャンネル管理Botのトークン
ADMIN_ID=管理者のDiscordユーザーID（数字）
```

### 4. 起動方法

#### ローカル手動起動
```bash
# ターミナル1（ステージBot）
cd stage_bot
../.venv/bin/python bot.py

# ターミナル2（個人チャンネル管理Bot）
cd channel_manager
../.venv/bin/python bot.py
```

#### Raspberry Pi 常時稼働（systemd ユーザーサービス ＋ `/update`）

2つのBotを独立した systemd ユーザーサービス（`ccm-bot.service` / `ccm-stage-bot.service`）として動かし、更新は別cgroupの `ccm-update.service` に委譲します。

前提ツール：`git` / `python3-venv` / `flock`（util-linux）/ `timeout`（coreutils）  
既存リポジトリが `~/CCM` 以外にある場合は、各 `.service` 内の `%h/CCM` を実パスに合わせてください。

```bash
cd ~/CCM
git switch main
git pull --ff-only origin main

mkdir -p ~/.config/systemd/user ~/.local/lib/ccm
cp deploy/systemd/ccm-bot.service deploy/systemd/ccm-stage-bot.service deploy/systemd/ccm-update.service ~/.config/systemd/user/
install -m 700 scripts/update.sh ~/.local/lib/ccm/update.sh

systemctl --user daemon-reload
systemctl --user enable --now ccm-bot.service ccm-stage-bot.service
# ログアウト後・再起動後も常駐させるための初回設定
sudo loginctl enable-linger "$USER"
```

##### 更新の実行
- シェルから更新：`systemctl --user start ccm-update.service`
- Discordから更新：`ADMIN_ID` 本人が `/update` を実行（60秒クールダウン＋排他ロックで多重起動防止）

更新スクリプト（`~/.local/lib/ccm/update.sh`）の処理順：
1. `main` ブランチ・追跡ファイルの未変更・`.venv`・両Botユニットの存在を確認し、排他ロック取得
2. **Bot停止前に** `git fetch origin main` と `git merge-base --is-ancestor HEAD FETCH_HEAD` で到達性・fast-forward可否を検証（通信障害や履歴乖離で不要な停止を起こさない）
3. 両Bot停止 → `git pull --ff-only origin main` → `pip install -r requirements.txt` → `pip check`
4. 両Bot起動 → 5秒後にそれぞれの `is-active` を個別確認（pull/依存更新失敗時も `trap` で現行チェックアウトから両Bot再起動を試行）

> `scripts/update.sh` や `deploy/systemd/*.service` 自体が更新された場合は、上記 `cp` / `install` と `systemctl --user daemon-reload` を再実行してください。

##### 状態・ログ確認
```bash
systemctl --user status ccm-bot.service ccm-stage-bot.service ccm-update.service
journalctl --user -u ccm-update.service -n 100 --no-pager
journalctl --user -u ccm-bot.service -u ccm-stage-bot.service -n 100 --no-pager
```

### 5. Discord 上での初回設定

- **ステージBot**: 管理者が `/stage-setup trigger:#作成用ボイスチャンネル category:#イベント（任意）` を実行
- **個人チャンネル管理Bot**: 既存メンバーがいる場合は管理者が `/sync_channels`（個別は `/link_channel`）を実行し、`/audit_data` で整合確認
- **TL機能を使う場合**: `channel_manager/timeline_settings.json` の `audience_role_names` を確認し、管理者が `/tl_setup` → 必要に応じ `/tl_boundary`・`/tl_interval`・`/tl_notify` を実行

---

## 機能・コマンド一覧

### ステージBot（`stage_bot/`）

#### 仕組みと権限設計
- 作成用VCへ参加すると `🎤・{username} のステージ` を自動作成し、移動→ステージ開始→入室確認（最大10秒待ち）後にスピーカー招待を送信します。
- 作成中にVCから退出していた場合は、空ステージを放置せず即座に削除します。連続入退出による重複作成もユーザー単位ロックで防止します。
- **公開範囲**: `@everyone` には閲覧・接続を許可せず、`member` / `ex_member` ロールに閲覧・接続・配信・チャット送信・履歴閲覧・発言リクエストを許可します（オンボーディング未完了者には表示しません）。非公開へ切り替えるとロールの閲覧・接続を外し、個別招待・パスワード・チケット認証済みユーザーのみ入室可能になります。
- **作成者とサブ管理者の権限分離**: `creator_id` を永続化し、**ステージ終了**および**サブ管理者の追加/解除**は作成者とサーバー管理者に限定します。サブ管理者には非公開ステージへの閲覧・接続権限を付与しますが、Discord上の `manage_channels` は付与しません。
- **代理投稿防止・URL検証**: 招待パネル送信・配信告知送信では、送信先チャンネルに対して実行者自身が閲覧・送信権限を持つことを検証し、送信後にセレクトメニューを無効化します。配信URLは `urlparse` で厳格検証し、ホスト名ベースでプラットフォームを判別します。
- **認証保護**: パスワード入力・チケット認証にはユーザー単位の試行レート制限（60秒あたり5回）があります。使い捨てチケットは英数字8文字（均一エントロピー）で発行します。
- 参加者が0人になると自動削除します（再起動時の空ステージ掃除と利用中ステージの権限補正も自動実行）。

#### スラッシュコマンド
| コマンド | 権限 | 内容 |
| --- | --- | --- |
| `/stage-panel` | 作成者 / サブ管理者 | 参加中の一時ステージのコントロールパネルを表示 |
| `/stage-reaction` | 全員 | 参加中ステージのチャットへ送る絵文字ピッカーを表示（30秒クールダウン） |
| `/stage-join` | 全員 | パスワード付き非公開ステージを選択して参加 |
| `/stage-ticket` | 全員 | 1回限りのチケットコードを入力して参加 |
| `/stage-help` | 全員 | 使い方・コマンド一覧を表示 |
| `/stage-setup` | サーバー管理 | 作成用トリガーVC・作成先カテゴリを設定 |
| `/stage-botstatus` | サーバー管理 | レイテンシ・稼働時間・稼働ステージ数・JSON整合性を読取専用で確認 |
| `/stage-recent-errors` | Bot所有者専用 | 直近のエラーログ（1〜500行）を表示・添付 |

---

### 個人チャンネル管理Bot（`channel_manager/`）

#### 1. オンボーディングと個人チャンネル
- 新規参加時に「ようこそ」カテゴリへ本人専用の案内チャンネルを作成し、**規約同意 → 参加区分（在学生・既卒生／外部参加）→ 学年選択**を経て個人チャンネルを作成します（完了後3秒で案内チャンネルを自動削除）。Botアカウントの参加・退出は対象外です。
- 学年・区分ごとのカテゴリ（`GRADE_CATEGORIES` と `日報_外部参加`）が49チャンネルに達すると `-2`, `-3`… を自動作成します。
- 各カテゴリの先頭に共有の **`📌チャンネル一覧`** を自動維持します。一覧を閲覧できる全ロール・メンバーが閲覧可能なチャンネルのみ掲載し、個別・ロール単位の閲覧制限があるチャンネルや非表示チャンネルは名前・リンク・所有者名・件数から除外します（未キャッシュの個別権限がある場合は安全側で非掲載）。
- `/find` でも非表示チャンネルおよび実行者に閲覧権限がないチャンネルを除外します。
- 全プライベートカテゴリ・チャンネルの作成/復元/非表示時にBot自身（`guild.me`）の権限を明示設定するため、`Administrator` 権限なしで全機能が動作します。

#### 2. 退出・非表示・公開アーカイブ（`/leave`）
| 選択 / 経路 | 動作 |
| --- | --- |
| `/leave` → **削除してから退出** | チャンネル削除成功（または既に削除済み）後に管理記録（JSON）も消去してキック |
| `/leave` → **非表示にして退出** | 管理者・Bot以外から非表示にし `hidden_channels.json` へ記録。`HIDDEN_RETENTION_DAYS`（初期30日）経過後に自動完全削除 |
| `/leave` → **そのまま残す** | `kept_channels.json` へ公開アーカイブとして記録してからキック。`on_member_remove` で非表示化されず、一覧・TL掲載を維持し、`/cleanup_ghost_permissions` でも所有者権限を温存。再参加時は自動で通常チャンネルへ復帰 |
| `/leave` を使わない退出・キック・BAN | `on_member_remove` で案内チャンネル（権限上書きで特定）を削除し、個人チャンネルを非表示化＋30日保持カウント開始 |

> 個人チャンネルのお気に入り機能（`/setup_selfpanel`・⭐ブックマークカテゴリ）は Discord の500チャンネル上限対策のため廃止しました。

#### 3. 審査付き招待（`/invite`）
1. メンバーが `/invite`（60秒クールダウン）で **相手の名前** と **人物・関係性** を申請
2. `ADMIN_ID` へDMで審査パネルが届く（審査期限7日・Bot再起動時もボタン復元）
3. 承認時にのみ `ようこそ`・個人チャンネル・一覧・非表示チャンネルを除いた安定テキストチャンネルへ **1回限り・24時間有効** の招待を単回POSTで発行し、申請者へ転送用メッセージをDM（審査メモは含めない）
4. DMを受け取れない場合は `/invite_status` で本人・管理者のみ同じリンクを確認可能（再発行しない）

- 状態は `flock`（POSIX）＋atomic replace＋`fsync` で `invite_requests.json` に保存し、破損時は空データに戻さず停止します。
- 発行POSTは自動再試行せず、通信タイムアウトや保存失敗時は `issuing` / `failed` のまま停止します。不明時はBot停止後に監査ログ・Discord招待一覧・JSONを照合し、失効確認後に `state` を `cancelled` へ変更してください。

#### 4. TL・日報ガチャ・リアクション検索
- `/tl_setup` で「タイムライン」カテゴリと読み取り専用 `tl` を作成し、最近の投稿がある対象カテゴリごとに1件ずつランダム紹介（外部AI不使用）。
- **カテゴリ境界**: Discord並び順で境界カテゴリより下のみ対象（IDで固定管理し、境界不明・同名重複時は安全停止して `/tl_boundary` を案内）。
- **閲覧権限チェック**: `shared_audience` により、TL閲覧可能な全ロール・メンバーが元チャンネルを閲覧＋履歴参照できる場合のみ転載（未キャッシュメンバーの拒否設定もfail-closedで除外）。
- **全体通知**: 初期値OFF。`/tl_notify mode:once` で各配信回の1投稿目のみ `@everyone` 通知（候補0件の回・同枠の再試行では通知しない）。
- **再紹介制限と履歴分離**: 一度紹介した投稿は `repeat_cooldown_hours`（初期168時間）除外します。自動TLの履歴（`recent_picks`）と手動 `/diary_gacha` の履歴（`gacha_recent_picks`）は分離しているため、手動ガチャで自動TL候補が枯渇しません。
- 設定は `channel_manager/timeline_settings.json`（既定値：`source_mode: "all"`, `interval_hours: 24`, `timeline_lookback_hours: 24`, `lookback_hours: 720`, `messages_per_channel: 200`, `repeat_cooldown_hours: 168`, `notification_mode: "off"`）。状態は `channel_manager/data/timeline_state.json` に保存します。

#### 5. おみくじ用Excel出力（`/omikuji_export`）
- `ADMIN_ID` 本人が `/omikuji_export` を実行すると、登録済み・非表示の個人チャンネルおよび学年カテゴリ・`日報_外部参加` 内のテキストチャンネル（`📌チャンネル一覧` とBot投稿を除く）の全履歴から、カスタム絵文字 `Ni_logo2W` / `Ni_logo1B` が付いた本文あり投稿をバックグラウンド収集します。
- 再実行で進捗確認、完了後に「おみくじ（番号・文言・ユーザーID）」「出典」「使い方・取得結果」の3シート構成でExcelを本人だけに添付返却します（`start` で開始番号指定、`refresh:True` で再収集）。
- セル先頭が `=` / `+` / `-` / `@` 等の場合は文字列型＋`quotePrefix=True` を設定し、Excel上で編集しても数式として実行されないようにしています。結果はメモリ保持のためBot再起動で消えます。

#### スラッシュコマンド一覧
- **メンバー用**
  - `/help` — コマンド一覧を表示
  - `/find` — 名前の一部から閲覧可能な個人チャンネルを検索
  - `/rename` — 自分の個人チャンネル名を変更
  - `/invite` / `/invite_status` — 審査付き招待の申請・状態確認
  - `/diary_gacha` — ランダムな日報を1件抽選（自分のみ表示・60秒クールダウン）
  - `/reaction_search` — リアクション付き投稿を検索（自分のみ表示・60秒クールダウン）
  - `/mydata` — 自分の登録・非表示状態を確認
  - `/export_my_channel` — 自分のチャンネル投稿履歴をDMで受け取る（300秒クールダウン・上限8MB）
  - `/delete_my_data` — 在籍したまま自分のチャンネルと登録データを削除
  - `/leave` — チャンネルの扱い（削除／非表示／公開アーカイブ）を選んで退出
  - `/privacy` — データの取り扱い説明を表示
- **管理者用（サーバー管理／`ADMIN_ID` 専用）**
  - `/sync_channels` / `/link_channel` / `/check_channel` — 個人チャンネルの一括・手動紐付けと確認
  - `/update_index` — 全個人カテゴリの `📌チャンネル一覧` を再生成
  - `/reset` — メンバーのロール・個人チャンネルを初期化してオンボーディングを再開（事前・事後DM通知）
  - `/audit_data` — JSONとDiscord実態の不整合・非表示チャンネルのロール権限残存を検出
  - `/cleanup_ghost_permissions` — 退出済みメンバーの残留権限を検出・削除（`dry_run:True` で確認後実行・公開アーカイブ所有者は保護）
  - `/tl_setup` / `/tl_interval` / `/tl_boundary` / `/tl_notify` / `/tl_post` / `/tl_stop` — TL設定・境界管理・通知・配信制御
  - `/omikuji_export` — おみくじ候補の収集・進捗確認・Excel出力（`ADMIN_ID` 本人のみ）
  - `/update` — Raspberry Pi 上の2つのBotをまとめて更新・再起動（`ADMIN_ID` 本人のみ）
  - `/botstatus` / `/recent_errors` — 稼働状況確認・直近エラーログ確認（1〜500行）

---

## カスタマイズ

- **ステージBot（`stage_bot/storage.py`）**: `DEFAULT_NAME_TEMPLATE` / `DEFAULT_TOPIC_TEMPLATE`（`{username}` 置換）
- **個人チャンネル管理Bot（`channel_manager/storage.py`）**: `GRADE_CATEGORIES`、`HIDDEN_RETENTION_DAYS`（既定30日）、`MAX_CHANNELS_PER_CATEGORY`（既定49）、`RULES_TEXT`
- **TL設定（`channel_manager/timeline_settings.json`）**: `audience_role_names`、`source_mode`（`all` / `listed`）、`source_category_names`、`repeat_cooldown_hours` 等

---

## 開発・テスト

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
```

- テストは一時ディレクトリ・ダミー環境変数・Discord APIモックを使用し、本番Botや実データへは一切接続しません。
- `tests/test_invites.py`（`fcntl`）および `tests/test_updater.py` のシェルテストは Linux 環境向けです。GitHub Actions（`.github/workflows/tests.yml`）の `ubuntu-latest`（Python 3.11 / 3.13）で全テストを実行しています。
- 修正時のルールやモジュール対応表は `AGENTS.md` を参照してください。
