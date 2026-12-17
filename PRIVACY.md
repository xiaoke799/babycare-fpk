# 隐私政策 / Privacy Policy

**生效日期 / Effective Date**：2026-12-17  
**版本 / Version**：1.2  
**项目名称 / Project**：育儿宝 (babycare-fpk)  
**作者 / Author**：xiaoke799

---

## 中文版本

### 1. 信息收集

育儿宝是一款本地运行的 NAS 应用，我们收集以下信息以提供服务：

#### 1.1 宝宝基本信息
- 姓名（或昵称）
- 生日
- 性别
- 头像照片（可选）

#### 1.2 成长数据
- 身高、体重、头围
- BMI 指数

#### 1.3 日常照护记录
- 喂奶记录（时间、奶量、哺乳侧、喂养类型）
- 睡眠记录（时间、时长、质量、小睡 / 夜间标记）
- 换尿布记录（大小便、性状、颜色、臀部皮肤）
- 吸奶记录（左右侧时长、奶量）
- 趴睡训练记录
- 其他照护事件（洗澡、按摩、玩耍、游泳、户外、喝水、补剂，含时长与用量）
- 早教 / 亲子活动打卡记录

#### 1.4 健康档案
- 体检记录（医院、医生、检查结果）
- 体温记录（测量部位、数值、是否发热）
- 用药记录（药名、剂量文本、给药时间）
- 疫苗记录（疫苗名称、厂家、批号、剂次、接种日期、不良反应、抗体结果）
- 过敏测试记录、辅食过敏史
- 囟门检查记录、出牙记录
- 检验指标（名称、数值、参考区间、异常标记）
- 视听力筛查结果与转诊记录
- 健康随访计划与提醒（体检、疫苗、自定义待办）

#### 1.5 发育数据
- 成长里程碑
- ASQ 发育筛查评分（由您按已购问卷结果录入）
- 出牙记录
- 发育飞跃期记录

#### 1.6 内容记录
- 育儿日记（含正文内嵌图片）
- 成长对比照片、宝宝头像

#### 1.7 配置与派生信息
- 家庭成员 / 记录者名称（用于标注"这条是谁记的"）
- 今日奶量目标（估算值或您填写的医生方案）
- 自定义倒计时事项
- 知识库收藏与完成记录
- 小萌（AI 助手）对话历史（本地保存，可删除）
- 通知与集成配置：企业微信 / 钉钉 / 飞书 / Bark / PushPlus 的 webhook 地址或 token、Home Assistant 集成 API Token
- 应用偏好设置（时间制式、主题、提醒开关等）

> 以上均为**您手动录入或由应用基于您的操作产生**的记录，应用不采集通讯录、精确地理位置、设备标识、使用行为日志等与育儿记录无关的信息。所有数据存放在您 NAS 本地数据库中。

---

### 2. 信息存储

2.1 **本地存储**：所有数据均存储在您 NAS 设备的本地 SQLite 数据库中，不会自动上传至任何服务器。

2.2 **无云服务**：应用不包含云同步、云备份或远程数据访问功能（除用户主动配置的联网 AI 或推送通知外）。

2.3 **数据控制**：您随时可以查看、编辑、删除所有数据，也可以通过导出功能备份数据。

---

### 3. 信息共享

#### 3.1 默认情况
默认情况下，应用不会与任何第三方共享您的数据。

#### 3.2 推送通知（需用户主动配置）

若在「通知设置」中填入企业微信 / 钉钉 / 飞书 / Bark / PushPlus 等 webhook 或 token，**提醒标题与内容会离开 NAS**，发送到对应第三方推送服务。请按需开启，并避免在推送正文中包含高度敏感的健康细节。

#### 3.3 AI 大模型功能（需用户主动启用）

育儿宝提供两种大模型使用模式：

##### 3.3.1 联网 API 模式（存在隐私风险，存在数据出境）

如果您在设置中启用了在线 AI 大模型服务，**为回答您这一次提问所必需的**以下信息会发送至您选择的 AI 厂商：

- 宝宝月龄、性别等基本信息
- 最新身高、体重、头围与百分位
- 与问题相关的记录摘要（按需检索，不做全量上传）：喂养 / 睡眠 / 尿布 / 吸奶 / 照护事件、体温 / 用药 / 疫苗 / 体检 / 检验与筛查、成长里程碑与发育记录、日记摘要
- 您提出的问题内容与本次对话的上下文
- 您选择发送给 AI 的照片
- 小萌执行"记录 / 修改 / 删除"时，您口述的内容与经您确认的字段值

> 助手能查询与改写的记录类型以应用内实际支持为准（含照护、体温、用药、疫苗、检验、筛查、提醒等）。应用按问题需要传来最小必要范围，不会整库上传；但**一旦您选择联网 API 模式，上述范围内的内容就会离开 NAS**，请据此判断是否使用。

**⚠️ 重要提示**：
- 启用此功能前，请仔细阅读对应 AI 厂商的隐私政策
- 数据会离开您的 NAS 本地存储环境，将受第三方服务商隐私政策约束
- 由此产生的数据泄露、隐私相关风险，需要由用户自行评估并承担
- 应用仅做接口转发，不会收集、留存您提交给 API 的内容
- 建议优先使用本地部署大模型方案以最大限度保护隐私

**数据出境提示**：若您选择的 AI 服务商服务器位于中国境外（例如 OpenAI、Kimi 等境外接口），或虽在境内但使用境外云服务节点，育儿数据将被传输至境外，构成**数据出境**。在启用前请充分了解该服务商的隐私政策，并自行评估是否需要依照《个人信息保护法》及《数据出境安全评估办法》《个人信息出境标准合同办法》履行相应的合规程序（如标准合同备案或安全评估）。本应用不对您选择的服务商所引发的合规责任承担责任。

##### 3.3.2 本地部署大模型模式（推荐，隐私优先）

如果您的飞牛 OS NAS 硬件性能满足大模型运行条件，强烈建议使用本地部署 LLM 方案：

- 大模型运行在 NAS 本机硬件，所有 AI 推理计算全部在本地完成
- 宝宝的照片、文字记录等全部数据不会离开你的 NAS 设备
- 完整保留本地隐私优势，完全契合育儿宝"数据本地私有"的产品设计初衷

---

### 4. 数据安全

4.1 应用运行在您的本地 NAS 设备上，数据存储于本地文件系统。

4.2 建议采取以下措施保护您的数据安全：
- 设置 NAS 设备访问密码
- 定期使用导出功能备份数据
- 限制 NAS 设备的网络访问权限
- 使用强密码保护飞牛 OS 账户

---

### 5. 儿童个人信息保护（重点章节）

5.1 **年龄认定**：本应用处理的**信息主体是未成年人（儿童）**，使用者是其父母或其他
监护人。因此，本应用处理的儿童信息均属于《中华人民共和国个人信息保护法》第三十一条
所称的**不满十四周岁未成年人个人信息**。

5.2 **敏感性认定**：本应用处理的儿童信息包含身高、体重、头围、体温、用药、过敏、
疾病与就诊记录等，属于第二十八条规定的**敏感个人信息（医疗健康类）**。

5.3 **监护人同意**：
- 本应用不设独立账号与密码体系，身份认证由飞牛 OS 网关承担。
- 使用者应为儿童的**父母或者其他监护人**，并在**首次启动时勾选确认**已阅读并同意
  本政策与《用户协议》（未勾选无法进入主界面）。
- 应用会在您的 NAS 本地数据库中记录同意的**时间**与**政策版本号**
  （`consent_records` 表），仅用于证明已履行告知义务；该记录不含任何儿童信息内容。
- **撤回方式**：设置页提供「撤回同意」入口，清除同意记录并同时停用 AI 数据外发
  功能。撤回不影响撤回前基于同意已进行的处理活动。

5.4 **最小必要**：本应用仅收集实现育儿记录功能所必需的信息，**不收集**身份证号、
精确地理位置、通讯录、生物识别信息等与育儿记录无关的个人信息。

5.5 **不用于商业目的**：本应用为开源工具软件，**不含广告、不设用户画像、不向任何
第三方出售或共享**儿童信息。唯一例外是您**主动配置**的推送通知与 AI 大模型服务
（见第 3 节），相关流向由您本人选择并承担。

5.6 **数据本地化**：默认配置下全部儿童信息存储在您自己的 NAS 设备中；应用本身
不建立任何服务器端用户数据库，不主动上传任何数据。

5.7 **删除宝宝档案为不可逆操作**：删除操作受安全码保护以防误删，但一旦完成，
相关儿童信息将被物理删除且无法找回，请在删除前先行导出备份。

---

### 6. 数据删除

6.1 您可以通过以下方式删除数据：
- 在应用中删除单个记录
- 删除宝宝档案（将级联删除所有相关数据）
- 通过系统设置重置应用数据
- 卸载应用（可选择保留或删除数据）

6.2 使用联网 AI 功能时发送至第三方服务商的数据，其删除受该服务商隐私政策约束，请直接联系对应服务商处理。

---

### 7. 政策更新

7.1 本隐私政策以版本号标识，更新后的版本将在应用内「设置 → 隐私政策」页面与项目仓库同时发布。

7.2 **实质性变更**（如新增收集信息、变更共享范围、变更存储期限）时，应用会在下次启动时重新提示并要求您再次确认同意后方可继续使用。

7.3 您不同意更新后的政策时，可停止使用并删除应用数据。

---

### 8. 信息主体权利行使

8.1 您可在应用内自助行使下列权利，无需联系作者：

| 权利 | 操作路径 |
|---|---|
| 查阅 | 各记录页查看全部已录入数据 |
| 更正 | 点击任意记录进行编辑 |
| 删除 | 删除单条记录 / 删除宝宝档案（级联）/ 重置应用数据 |
| 导出 | 导出 JSON、疫苗 CSV，或生成含相册的 ZIP 备份包 |
| 撤回同意 | 设置页「撤回同意」，清除同意记录并停用 AI 数据外发 |

8.2 涉及**飞牛 OS 账户**本身的注销，请在飞牛 OS 系统中操作；本应用不持有账户凭据。

8.3 **未成年人信息主体的权利**由其监护人代为行使。监护人有权代未成年人查阅、
更正、删除其信息。

8.4 若您对权利行使有疑问，可通过下方联系方式提出，我们将在 **15 个工作日**内答复。

---

### 9. 存储期限

9.1 儿童个人信息在您使用本应用期间**持续存储于您的 NAS 设备**，应用不对数据设置
自动过期时间——删除时机由您决定。

9.2 彻底清除的路径：删除全部宝宝档案 → 重置应用数据 →（可选）清理 NAS 上的备份文件。

9.3 **备份文件同样包含全部儿童信息**：ZIP 备份、JSON 导出、CSV 导出均包含明文
数据，其保存期限由您决定。建议定期清理过期备份，勿将其长期留放在共享目录、
移动硬盘或他人可访问的位置。

9.4 使用联网 AI 功能期间，数据按对应服务商的留存政策处理，请一并向其行使删除权利。

---

### 10. 联系我们

如有任何隐私问题、权利行使请求或投诉，请通过飞牛 OS 应用中心或
GitHub 项目页面联系作者 xiaoke799。我们将在收到请求后 **15 个工作日**内答复。

---

## English Version

### 1. Information Collection

BabyCare is a locally-run NAS application. We collect the following information to provide services:

#### 1.1 Baby Basic Information
- Name (or nickname)
- Birthday
- Gender
- Avatar photo (optional)

#### 1.2 Growth Data
- Height, weight, head circumference
- BMI index

#### 1.3 Daily Care Records
- Feeding records (time, amount, nursing side, feeding type)
- Sleep records (time, duration, quality, nap / night flags)
- Diaper change records (wet/dirty, consistency, colour, skin condition)
- Pumping records (left/right duration, amount)
- Tummy time records
- Other care events (bath, massage, play, swimming, outdoor, water, supplements, with duration and amount)
- Early-education / parent-child activity check-ins

#### 1.4 Health Records
- Checkup records (hospital, doctor, results)
- Temperature records (site, value, fever flag)
- Medication records (drug name, dosage text, administration time)
- Vaccination records (vaccine, manufacturer, batch, dose number, date, adverse reactions, antibody results)
- Allergy test records, food allergy history
- Fontanelle exam records, teething records
- Lab indicators (name, value, reference range, abnormal flag)
- Vision / hearing screening results and referrals
- Health follow-up plans and reminders (checkups, vaccines, custom to-dos)

#### 1.5 Development Data
- Growth milestones
- ASQ screening scores (entered by you from a purchased questionnaire)
- Teething records
- Developmental leap records

#### 1.6 Content Records
- Parenting journals (including inline images)
- Growth comparison photos, baby avatar

#### 1.7 Settings and Derived Information
- Family member / recorder names (used to label "who logged this")
- Daily milk target (estimated value or the doctor's plan you entered)
- Custom countdown items
- Knowledge base favourites and completion records
- Xiaomeng (AI assistant) chat history (stored locally, deletable)
- Notification and integration settings: WeChat Work / DingTalk / Feishu / Bark / PushPlus webhook URLs or tokens, Home Assistant API token
- App preferences (time format, theme, reminder switches, etc.)

> All of the above is **manually entered by you or produced from your actions**. The App does not collect contacts, precise location, device identifiers or usage logs unrelated to parenting records. Everything is stored in the local database on your NAS.

---

### 2. Information Storage

2.1 **Local Storage**: All data is stored in a local SQLite database on your NAS device and is not automatically uploaded to any server.

2.2 **No Cloud Services**: The App does not include cloud synchronization, cloud backup, or remote data access features (except for online AI features or push notifications actively configured by the user).

2.3 **Data Control**: You can view, edit, and delete all data at any time, and export data for backup.

---

### 3. Information Sharing

#### 3.1 Default
By default, the App does not share your data with any third party.

#### 3.2 Push Notifications (Requires User Active Configuration)

If you enter WeChat Work / DingTalk / Feishu / Bark / PushPlus webhook URLs or tokens in notification settings, **reminder titles and content leave your NAS** and are delivered to those third-party push services. Enable only as needed and avoid including highly sensitive health details in push bodies.

#### 3.3 AI LLM Features (Requires User Active Configuration)

The App provides two LLM usage modes:

##### 3.3.1 Online API Mode (Privacy Risks)

If you enable online AI LLM services in settings, the following information **needed to answer this particular request** may be sent to the AI provider of your choice:

- Baby age, gender and basic information
- Latest height, weight, head circumference and percentiles
- Record summaries relevant to your question (retrieved on demand, never a full upload): feeding / sleep / diaper / pumping / care events; temperature / medication / vaccines / checkups / lab and screening; milestones and development records; journal excerpts
- Your question and the context of this conversation
- Photos you choose to send to AI
- When Xiaomeng logs, edits or deletes records: what you said and the field values you confirmed

> The record types the assistant can query or modify are those actually supported in the App (care, temperature, medication, vaccines, labs, screening, reminders and more). Only the minimum scope needed for the question is sent, never the whole database — but **once you choose online API mode, content within that scope leaves your NAS**.

**⚠️ Important Notice**:
- Please carefully read the privacy policy of the corresponding AI provider before enabling this feature
- Data will leave your NAS local storage environment and be subject to the third-party service provider's privacy policy
- Risks of data leakage and privacy issues arising therefrom shall be assessed and borne by the user
- The App only acts as an interface forwarder and does not collect or retain content you submit to the API
- It is recommended to prioritize local deployment LLM solutions to maximize privacy protection

##### 3.3.2 Local Deployment Mode (Recommended, Privacy-First)

If your Feiniu OS NAS hardware performance meets LLM operation requirements, it is strongly recommended to use the local deployment LLM solution:

- The LLM runs on NAS local hardware, with all AI inference computation completed locally
- Baby photos, text records and all other data will not leave your NAS device
- Fully preserves the local privacy advantage, completely aligning with the "data local private" product design philosophy

---

### 4. Data Security

4.1 The App runs on your local NAS device, with data stored in the local file system.

4.2 It is recommended to take the following measures to protect your data security:
- Set NAS device access passwords
- Regularly use the export function to backup data
- Restrict network access permissions for NAS devices
- Use strong passwords to protect Feiniu OS accounts

---

### 5. Children's Privacy

5.1 **Age determination**: the **data subjects are children**; the users are their parents or guardians. All children's information processed by the App therefore falls under "personal information of minors under 14" as defined in Article 31 of the PRC Personal Information Protection Law.

5.2 Parents or guardians are the sole controllers of children's data and should properly manage the children's information entered.

5.3 As a local tool application, data does not leave the device by default; all core features work offline.

5.4 **Minimal necessity**: the App only collects information necessary for parenting records and does **not** collect ID numbers, precise location, contacts or biometric data.

5.5 **Not for commercial use of children's data**: the App contains no advertising, no profiling, and does not sell or share children's information with third parties. The only exceptions are push notifications and AI services **you actively configure** (see Section 3).

5.6 **Data localisation**: by default all children's information stays on your own NAS; the App keeps no server-side user database and uploads nothing on its own.

5.7 **Guardian consent and withdrawal**: identity is handled by the fnOS gateway. The App records only the consent **time** and **policy version** in the local `consent_records` table to evidence that notice was given; that record contains no child information. You can withdraw consent in Settings, which clears the record and disables AI data egress.

---

### 6. Data Deletion

6.1 You can delete data in the following ways:
- Delete individual records in the App
- Delete baby profiles (will cascade delete all related data)
- Reset App data through system settings
- Uninstall the App (can choose to keep or delete data)

6.2 Data sent to third-party service providers when using online AI features is subject to deletion per that service provider's privacy policy; please contact the corresponding service provider directly.

---

### 7. Policy Updates

7.1 This policy is identified by a version number. Updated versions are published both in the App ("Settings → Privacy Policy") and in the project repository.

7.2 For **material changes** (new categories of data, wider sharing scope, different retention) the App asks you to confirm again on next launch before you can continue.

7.3 If you do not agree with the updated policy, you may stop using the App and delete your data.

### 8. Exercising Your Rights

8.1 You can exercise the following rights in the App without contacting the author:

| Right | Where |
|---|---|
| Access | All record pages show everything you entered |
| Rectification | Tap any record to edit |
| Erasure | Delete a single record / delete a baby profile (cascades) / reset App data |
| Portability | Export JSON, vaccine CSV, or a ZIP backup including the photo album |
| Withdraw consent | "Withdraw consent" in Settings clears the record and disables AI egress |

8.2 Account deletion for the **fnOS account** itself must be done in fnOS; the App holds no account credentials.

8.3 Rights of **minor data subjects** are exercised by their guardians, who may access, correct and delete the child's information.

8.4 Questions about exercising rights can be raised via the contact below; we reply within **15 working days**.

### 9. Retention Period

9.1 Children's information is **kept on your NAS for as long as you use the App**; there is no automatic expiry — deletion timing is up to you.

9.2 Full erasure path: delete all baby profiles → reset App data → (optionally) remove backup files on the NAS.

9.3 **Backups contain all children's information in plain text** (ZIP backup, JSON export, CSV export). Their retention is up to you; clean up old backups and avoid leaving them in shared folders, removable drives or anywhere others can reach.

9.4 While using online AI features, data is retained according to that provider's policy; exercise deletion rights with them as well.

### 10. Contact Us

For any privacy questions, please contact the author xiaoke799 via the Feiniu OS App Center or GitHub project page. We reply within **15 working days**.

---

## 中英文冲突处理 / Conflict Resolution

如中英文版本存在歧义或冲突，以**中文版本**为准。

In the event of any ambiguity or conflict between the Chinese and English versions, the **Chinese version** shall prevail.
