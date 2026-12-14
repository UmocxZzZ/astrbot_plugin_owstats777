# astrbot_plugin_owstats777

Astrbot 插件，封装 [Overstats](https://github.com/AddOneSecondL/Overstats) 本地 API，为 QQ/Telegram 等平台提供守望先锋数据查询功能。

> Forked from [AddOneSecondL/Overstats](https://github.com/AddOneSecondL/Overstats)

## 功能特性

- 玩家资料、战绩详情、段位历史查询
- 今日/昨日/周总结图片生成
- 快速/竞技强度分析
- AI 锐评（基于 Astrbot LLM）
- AI 开庭（审判视角分析）
- 省榜/英雄榜/选取率排行
- 商店、赛事、补丁查询
- 用户 BattleTag 绑定

## 安装方式

### 方式一：内置版（推荐）

内置版包含完整 Overstats 服务，无需额外部署。

1. 从 `release/` 目录下载 `astrbot_plugin_owstats777_bundled.zip`
2. 在 Astrbot WebUI 上传插件（或解压到插件目录）
3. 重启 Astrbot
4. 在插件详情页打开“大神账号授权”，安全保存大神 `role_id` 和 `token`
5. 发送 `ow help` 测试

### 方式二：普通版（暂不开放）

普通版需要单独部署 Overstats 服务。

1. 从 `release/` 目录下载 `astrbot_plugin_owstats777.zip`
2. 在 Astrbot WebUI 上传插件
3. 部署 Overstats 服务（参考 `overstats-ubuntu.tar.gz`）
4. 在插件配置中填写 `overstats_url`
5. 发送 `ow help` 测试

## 命令列表

| 命令 | 说明 |
|------|------|
| `ow help` | 显示帮助 |
| `ow 资料 [玩家] [自动/快速/竞技]` | 默认根据最近一次有数据的普通模式选择资料面板，也可指定快速或竞技 |
| `ow 战绩 [玩家] [模式] [筛选条件] [排序]` | 近期战绩图，可组合筛选和排序 |
| `ow 地图 [玩家]` | 本赛季地图场次、胜率、玩法分布与英雄使用情况 |
| `ow 详情 [玩家] 序号` | 单场详情图，不调用 AI |
| `ow 详情 [玩家] 序号 锐评` | AI 锐评图 |
| `ow 开庭 [玩家] 序号` | AI 开庭（审判视角） |
| `ow 段位 [玩家]` | 段位历史图 |
| `ow 今日/昨日/周 [玩家]` | 总结图 |
| `ow 强度 [玩家]` | 快速强度分析 |
| `ow 竞技强度 [玩家]` | 竞技强度分析 |
| `ow 同玩 [玩家1] [玩家2]` | 同玩查询 |
| `ow 排行 省榜 [省] [职责]` | 省榜排名 |
| `ow 排行 英雄 [省] [英雄]` | 英雄榜单 |
| `ow 排行 选取率 [模式]` | 英雄选取率 |
| `ow 绑定 [BattleTag]` | 绑定 BattleTag |
| `ow 解绑` | 解除绑定 |
| `ow 我的` | 查看绑定信息 |
| `ow 商店` | 当前商店商品 |
| `ow 赛事` | OWCS 赛事信息 |
| `ow 补丁 [大/小/最新] [总览/详情/英雄名/章节:s1] [页码]` | 补丁阅读器，支持 `ow 补丁 下一页`、`ow 补丁 上一页` |

### 战绩筛选和对局序号

已绑定的用户可以直接发送 `/ow 战绩 竞技 安娜 治疗最高`。查其他玩家时用完整 BattleTag，如 `/ow 战绩 Player#12345 快速 玩法:推车 职责:支援 死亡最少`。玩家名和筛选词重名时可用 `玩家:名字`。

- 模式：快速、竞技、角斗领域、角斗快速、角斗竞技。可以组合 `英雄:安娜`、`地图:国王大道`、`玩法:推车`、`职责:支援`。多个条件用空格分隔。
- 排序：击杀、助攻、伤害、治疗、阻挡、KDA 从高到低，死亡从少到多。可用 `排序:KDA`、`伤害最高` 或 `死亡最少`。未指定排序时按时间倒序，最多显示最近两个赛季内的 20 场。
- 序号从 1 开始。10 分钟内，同一用户在同一会话发送 `/ow 详情 1`、`/ow 详情 1 锐评` 或 `/ow 开庭 1`，都对应刚才列表的第一场。重新查询会替换列表，绑定或解绑会清除该用户的战绩列表。没有有效列表时，按指定玩家或绑定玩家的近期战绩查询。角斗领域只支持普通详情。

### 补丁阅读和资源更新

`/ow 补丁` 读取最新补丁，`/ow 补丁 详情 2` 查看正文第 2 页，`/ow 补丁 安娜` 按英雄筛选，`/ow 补丁 章节:s1` 按总览中的章节编号查看。翻页沿用同一份补丁快照；发送 `/ow 补丁 最新` 可重新选择最新补丁。

内置服务启动时先读取包内配置和本地缓存，再在后台刷新远端配置与图标。远端某一项失败时保留该项本地数据。赛季图优先使用本地文件，缺图时自动尝试补齐。运行时下载写入缓存，不覆盖包内配置。独立部署需同步更新 Overstats 服务才能使用新增接口。

## 配置说明

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `overstats_url` | `http://127.0.0.1:18080` | Overstats 服务地址 |
| `overstats_port` | `18080` | 内置服务端口 |
| `embedded_overstats` | `true` | 是否启用内置服务 |
| `dashen_role_id` | 空 | 大神 role_id（旧版备用配置） |
| `dashen_token` | 空 | 大神 token（旧版备用配置） |
| `default_timeout` | `120` | 默认请求超时（秒） |
| `ai_timeout` | `180` | AI 锐评/开庭超时（秒） |
| `ai_whitelist` | `[]` | AI 白名单用户列表 |
| `ai_cooldown_seconds` | `300` | AI 冷却时间（秒） |

## 大神账号授权

推荐在 AstrBot 插件详情页打开“大神账号授权”：

1. 新安装可直接录入 `role_id` 和 `token`
2. 已在插件设置中配置凭证的用户，可点击“迁移现有插件配置”
3. 凭证保存在 AstrBot 插件私有数据目录中，并会立即热更新到内置 Overstats；卸载时选择删除持久化数据会一并清除
4. 页面只显示脱敏后的 `role_id`，不会回显已保存的 token

页面现已支持网易大神扫码授权：扫码并确认后，插件会按大神网页协议在后端完成登录初始化，自动读取已绑定的战网账号 ID、转换 token，并保存到插件私有数据目录。若账号绑定了多个战网账号 ID，页面会要求选择一次；网易服务不可用时仍可使用下面的手动获取方式。旧版插件 KV 中的凭证会在首次启动时自动迁移并删除旧副本。

## 大神 ROLE_ID 手动获取（备用）

1. 打开大神充值中心：https://pay.ds.163.com/activity/ld5?addSkeleton=1&channel=yydc_cps10.cczx&setId=67b466a5b8cf7e3576aa3521
2. 确认已登录并绑定战网账号
3. F12 打开开发者工具 → Network（网络）
4. Ctrl+F5 强制刷新页面
5. 在网络请求中搜索 `&role_id`
6. 复制 `role_id` 后面的数字（如 `114514191`）

## 大神 Token 手动获取（备用）

1. 打开大神主页 https://ds.163.com/
2. F12 打开控制台
3. 运行以下脚本（替换 `YOUR_ROLE_ID`）：

```javascript
(async () => {
  const url = "https://inf.ds.163.com/v1/web/game/report/getReportToken";
  const payload = {
    appKey: "bn",
    roleId: "YOUR_ROLE_ID",
    server: "1",
    source: 1,
    type: "yearly",
  };
  function getCookie(name) {
    return (
      document.cookie
        .split("; ")
        .find((row) => row.startsWith(name + "="))
        ?.split("=")
        .slice(1)
        .join("=") || ""
    );
  }
  const body = JSON.stringify(payload);
  const sigMod = await window.sig.default();
  const signRaw = sigMod.gen_sign(body);
  const signObj = JSON.parse(signRaw);
  const xsrf = getCookie("GL-XSRF-TOKEN");
  const uid = getCookie("GOD_UUID");
  const deviceId =
    localStorage.getItem("ns-client-id") ||
    localStorage.getItem("ds-website-uuid") ||
    "";
  const resp = await fetch(url, {
    method: "POST",
    credentials: "include",
    headers: {
      "Content-Type": "application/json;charset=UTF-8",
      "GL-ClientType": "61",
      "GL-DeviceId": deviceId,
      "GL-Uid": uid,
      "GL-X-XSRF-TOKEN": xsrf,
      "GL-CheckSum": signObj.sign,
      "GL-Nonce": String(signObj.timestamp),
    },
    body,
  });
  const text = await resp.text();
  try {
    const json = JSON.parse(text);
    console.log("role_id =", json?.result?.roleId || payload.roleId);
    console.log("token =", json?.result?.token || "");
  } catch (e) {
    console.log("not json");
  }
})();
```

4. 将输出的 `role_id` 和 `token` 填入插件配置

## 已验证环境

- **Windows 11**：Python 3.10 / 3.12  
  支持 AstrBot Launcher（x86_64）

- **Ubuntu 24.04**：Python 3.13（x86_64，uv 管理 Astrbot 部署）  

- **OpenWRT / iStoreOS 24.10.2**：Docker 部署  
  （Rockchip RK3399，NanoPi R4s，arm64）

- **Astrbot 版本**：v4.25.5

## 排障

常见问题请参考 [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
