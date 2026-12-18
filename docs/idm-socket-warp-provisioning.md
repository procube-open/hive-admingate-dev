# IDM 接続先の socket-warp プロビジョニング

OS 種別と SWC ゾーンを指定した接続先は、接続先ごとに listener で経路を開き、パスワードを更新してから経路を閉じます。Windows の転送先は WinRM HTTP の 5985 番です。AdminGate には元のホスト名と接続ポートを登録します。更新や経路の確立・解放が失敗した場合、対象の AdminGate 登録は行いません。経路の解放後に AdminGate の登録が失敗した場合も、更新済みパスワードは元に戻りません。

## 運用条件

- listener の 12101 番をプロビジョニング専用に予約し、他の API クライアントやサービスから使用しないでください。`/list` と `/open` は原子的ではなく、既存 listener には所有者の確認機能がないため、この予約が必須です。AdminGate の既定ポート範囲 `12000-12100` には含まれません。
- すべての provtools は同じ PostgreSQL データベース、専用ポート設定、listener インスタンスを使用してください。接続先の各 playbook 実行を PostgreSQL advisory lock で直列化します。直接接続や削除も含め、接続先の処理には PostgreSQL が必要です。API と TCP の接続も同じ listener インスタンスに到達する必要があるため、複数レプリカへの振り分けは使用できません。
- 接続中の DB 切断や異常終了時の競合を避けるため、予約状態も同じ DB の `idm3_socket_warp_provisioning_guard` テーブルに保存します。DB ユーザーにはテーブルの作成・参照・更新権限が必要です。ロックと予約を共有しない旧バージョンの provtools を同時に使用しないでください。

`inventory/idm.yml` の `SOCKET_WARP_PROV_PORT` を変更する場合は、全 provtools で同じ未使用の予約ポートを指定します。必要に応じて `SOCKET_WARP_LISTENER_API_URL` と `SOCKET_WARP_CONNECT_HOST` を設定できます。既定値はそれぞれ `http://socket-warp-listener:8080` と `socket-warp-listener` です。DB 接続先は `SOCKET_WARP_LOCK_DB_HOST`、`SOCKET_WARP_LOCK_DB_NAME`、`SOCKET_WARP_LOCK_DB_USER`、`SOCKET_WARP_LOCK_DB_PASSWORD` で設定します。

## 異常終了時

処理が強制終了した場合や `/open`・`/close` の結果が不明な場合、DB の予約が残り、以降の SWC プロビジョニングは失敗します。予約ポートが `/list` に存在する場合も上書き・自動削除しません。すべての provtools の実行と保留中の listener リクエストが停止していること、経路の所有者と影響範囲を確認してから、必要に応じて管理者が listener の `/close` で当該ポートを解放してください。

その後、同じ DB の `idm3_socket_warp_provisioning_guard` から該当する予約ポートの行を削除して再実行できます。例えば既定ポートの場合は `DELETE FROM idm3_socket_warp_provisioning_guard WHERE port = 12101;` です。応答不明やポート競合時には、対象側のパスワードと AdminGate の登録状態も確認してください。
