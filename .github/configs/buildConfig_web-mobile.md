# buildConfig_web-mobile.json 說明

所有 cc_new 專案（Cocos Creator 3.8.8）共用的 web-mobile build config。

CI 的 `actions/build-cocos-mobile` 會以 `--build "configPath=...\buildConfig_web-mobile.json"` 傳給 Cocos，各專案本機 build 面板的設定（`profiles/v2/packages/builder.json`，沒進 git）不會被使用。

這裡只放必要項目。沒列出的設定（引擎模組、WebGL2、physics、inlineEnum、packAutoAtlas 等）一律使用 Cocos 預設值，或各專案自己的專案設定（`settings/v2/packages/engine.json`），跟改用共用 config 之前的 CI 行為一致。

## 欄位

| 欄位 | 值 | 用途 |
|---|---|---|
| `platform` | `web-mobile` | 建置平台：手機網頁版 |
| `debug` | `false` | 關閉 debug 模式：程式碼會壓縮混淆、不輸出除錯資訊（正式上線用） |
| `md5Cache` | `true` | 產出的檔名加上 MD5 hash，內容變更後檔名不同，避免玩家吃到 CDN／瀏覽器的舊快取 |
| `buildPath` | `project://build` | 輸出根目錄：專案底下的 `build` 資料夾 |
| `outputName` | `web-mobile` | 輸出資料夾名稱 → `build\web-mobile`。`upload-s3`、`upload-remote-bundle`、`deploy_cc.yaml` 的 .pack 修正、gif／png 搬移都寫死讀這個路徑，**不可改** |
| `taskName` | `web-mobile` | 建置任務名稱，跟 `outputName` 保持一致 |
| `startScene` | `f83a3db4-acd8-4197-b389-2f8a0e6d0976` | 起始場景 = `load.scene` 的 uuid（所有專案都相同） |
| `scenes` | 只有 `load.scene` | 要打包的場景清單。`test.scene` 等測試場景不打包：各專案不一定有，程式也只會 `loadScene('load')` |
| `scenes[].url` | `db://assets/game/scene/load.scene` | 場景路徑 |
| `scenes[].uuid` | `f83a3db4-acd8-4197-b389-2f8a0e6d0976` | 場景 uuid，需與 `startScene` 一致 |
| `__version__` | `1.3.9` | build config 格式版本，Cocos 依此判斷是否需要轉換舊格式，不要手動修改 |

## 修改注意事項

- 新增欄位前先確認所有專案都適用；只有單一專案需要的設定請改在該專案的專案設定。
- 新專案的 `load.scene` uuid 必須是 `f83a3db4-acd8-4197-b389-2f8a0e6d0976`，否則起始場景會找不到。
- WebGL2：目前照各專案設定（只有 99956 開啟）。若要全面開啟，加上
  `"overwriteProjectSettings": { "includeModules": { "gfx-webgl2": "on" } }`，
  上線前先用有自訂 shader 的專案（99930、99948）在實機測過。
