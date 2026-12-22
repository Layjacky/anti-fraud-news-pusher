# 数据契约：fraud_case 表

反诈小程序「动态」tab（`anti-fraud-miniprogram/pages/news/news`）与 H5 移动端「动态」页（`anti-fraud-backend/frontend/src/pages/dynamic`）共用的唯一数据源。
两端走同一组接口：`GET /mobile/knowledge/cases`（列表）与 `GET /mobile/knowledge/case/{id}`（详情）。
后端按 `created_at DESC` 分页返回，`status = 1` 才会被查到。

## 表结构

```sql
CREATE TABLE `fraud_case` (
  `id`              BIGINT        NOT NULL AUTO_INCREMENT,
  `title`           VARCHAR(200)  DEFAULT NULL COMMENT '案例标题',
  `fraud_type`      VARCHAR(50)   DEFAULT NULL COMMENT '诈骗类型',
  `description`     TEXT          COMMENT '案例描述',
  `typical_scripts` TEXT          COMMENT '典型话术(JSON)',
  `risk_features`   TEXT          COMMENT '风险特征(JSON)',
  `prevention_tips` TEXT          COMMENT '防骗要点',
  `loss_amount`     DECIMAL(12,2) DEFAULT NULL COMMENT '涉案金额',
  `source`          VARCHAR(100)  DEFAULT NULL COMMENT '来源',
  `status`          TINYINT       DEFAULT 1,
  `created_at`      DATETIME      DEFAULT CURRENT_TIMESTAMP,
  `updated_at`      DATETIME      DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  `deleted`         TINYINT       DEFAULT 0,
  `views`           INT           NOT NULL DEFAULT 0,
  PRIMARY KEY (`id`),
  KEY `idx_fraud_type` (`fraud_type`)
)
```

## 字段填写要求

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `title` | 是 | string 6–200字 | 格式参考现有数据：**「诈骗类型名：手法概括，结局」**，例：`网络刷单诈骗：小额返利诱人入局，大额充值血本无归`。不要用新闻原标题直接当标题；超过 200 字会被脚本拒绝 |
| `fraudType` | 是 | enum | 必须是下表 `type_code` 之一，无法归类时显式填 `OTHER`；留空会被脚本拒绝 |
| `description` | 是 | text ≥30字 | 案情经过，建议 200–400 字（UTF-8 ≤65535 字节）。写清：受害人怎么接触骗子 → 骗子用了什么话术 → 转了多少钱 → 结局。结尾带一句警方提醒 |
| `typicalScripts` | 是 | string[] | 非空数组，建议 3–5 条**按时间顺序**的作案步骤，每条 10–25 字（超出 3–5 条脚本会提醒）。写行为流程，不是喊口号 |
| `riskFeatures` | 是 | string[] | 非空数组，建议 3–4 条可识别的**危险信号**，每条 8–20 字（超出 3–4 条脚本会提醒）。例：`放款前要求交钱`、`要求开屏幕共享` |
| `preventionTips` | 是 | string 1–500字 | 纯文本，2–3 条防骗要点，用 `；` 分隔。例：`所有刷单都是诈骗；不向陌生平台充值；兼职只走正规渠道`；超过 500 字会被脚本拒绝 |
| `lossAmount` | 否 | number / string | 涉案金额（元）。支持数字或中文单位写法（如 `32万`、`1亿2千万`、`3万5千`、`人民币32万元`），拒绝负数、布尔值、`NaN`/`Inf`、`约`/`余` 等模糊词及超过 `DECIMAL(12,2)` 上限的值。新闻没提具体金额就留空，不要编 |
| `source` | 是 | string 1–100字 | 报道来源。官方来源写机构名（`国家反诈中心`、`XX市公安局反诈中心`、`央视新闻`），媒体写媒体名；留空或超过 100 字会被脚本拒绝 |
| `url` | 否 | string | 原始报道链接。用于脚本同批 URL 精确去重以及 `--dry-run` / 入库输出里的溯源提示，**不会入库** |

## fraudType 枚举（与 fraud_type 表严格对应）

| type_code | 类型名 |
|---|---|
| `LOAN` | 网络贷款诈骗 |
| `BRUSH` | 网络刷单诈骗 |
| `PIGBUTCHER` | 杀猪盘诈骗 |
| `FAKECS` | 冒充客服退款诈骗 |
| `FAKE_FRIEND` | 假冒熟人诈骗 |
| `POLICE` | 冒充公检法诈骗 |
| `STOCK` | 荐股诈骗 |
| `SHOP` | 虚假购物诈骗 |
| `CAMPUS_LOAN` | 注销校园贷诈骗 |
| `GAME` | 买卖游戏币诈骗 |
| `OTHER` | 兜底：以上 10 类都套不上时使用 |

归类判断要点：贷款/放款收费 → `LOAN`；垫资返利 → `BRUSH`；网恋诱导投资 → `PIGBUTCHER`；
主动来电退款理赔 → `FAKECS`；冒充亲友领导借钱 → `FAKE_FRIEND`；冒充公检法安全账户 → `POLICE`；
荐股带单投资群 → `STOCK`；低价商品私下交易 → `SHOP`；注销校园贷征信 → `CAMPUS_LOAN`；
游戏装备账号交易 → `GAME`。新型手法（如 AI 换脸）优先看**它冒充谁、要受害人干什么**再归类。

## 前端展示形态（决定字段怎么写）

H5 移动端「动态」页（`frontend/src/pages/dynamic`）：
- 列表卡片：诈骗类型标签、涉案金额（`lossAmount` 有值才显示）、`title`、`description`（两行截断）、`source`、`createdAt`（格式 `YYYY-MM-DD HH:mm`）
- 详情页：类型标签、`title`、`source`、`createdAt`、涉案金额、`description` 全文，以及「典型作案流程」（`typicalScripts`）、「风险特征」（`riskFeatures`）、「防骗要点」（`preventionTips`，按 `；` 拆分）和同类案例
- 支持按诈骗类型（`fraudType`）筛选，`createdAt` 决定排序，写新案例即排在最前

小程序列表页 `pages/news/news.wxml` 只显示四项：
- `title`（标题）
- `lossText`（由 `lossAmount` 格式化：≥1万 显示"X万"，否则"X元"；**为空则整块不显示**）
- `description`（描述全文）
- `source`（来源，历史数据为空时前端兜底显示"国家反诈中心"；新写入数据由脚本强制必填）

详情页 `pages/case-detail` 额外显示 `typicalScripts`、`riskFeatures`、`preventionTips`。
所以 `description` 必须能独立读懂，不能写"详见正文"这类依赖上下文的句子。

## 数据库连接

脚本从环境变量读，缺省值与后端 `application.yml` 本地开发配置一致：

```
AF_DB_HOST=localhost   AF_DB_PORT=3306   AF_DB_NAME=anti_fraud
AF_DB_USER=root        AF_DB_PASSWORD=123456
```

生产库请用环境变量覆盖，**不要把真实密码写进技能文件**。

## 注意

- `news_item` 表（后端 `MobileNewsController`）小程序目前**没有调用**，写进去不会显示。别写错表。
- `fraud_case` 有逻辑删除字段 `deleted`，MyBatis-Plus 会自动过滤；脚本的 `--list` 与去重查询同样只看 `deleted = 0` 的记录（其中 `status = 0` 的停用记录仍参与去重，并在 `--list` 中标记 `[停用]`）。
- 去重仅比对最近 500 条未删除记录，且表结构未存 `url` 或新闻发布时间、无唯一索引；并发写入或超过 500 条的历史案例需人工留意。
