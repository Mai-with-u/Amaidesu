# 虚拟形象接入：VTS、Warudo、VRChat 与表情差分立绘

本文说明怎样让 Amaidesu 驱动各虚拟形象平台：形象自己眨眼、看来看去，主播说话时表情跟着情绪变、嘴跟着声音动，身体跟着情绪换站姿，来礼物时挥手，AI 还能点名做动作。

各平台在系统里的角色与跨平台机制，见[虚拟形象架构](../architecture/avatar-platform.md)。

> 阅读前提：项目已完成[快速开始](../getting-started.md)的安装步骤，`config/` 下的配置文件已经生成。下文的 `config/avatar.toml` 指项目里的虚拟形象配置文件。

## VTube Studio（VTS）

VTS 是默认平台：装好 VTube Studio、加载好模型，Amaidesu 这边启用即可，VTS 里不需要做面捕配置。

### 它是怎么连起来的

一条 WebSocket 通道（默认本机 8001 端口，与 VTS 插件 API 默认一致）：Amaidesu 作为插件连入 VTS，逐帧写捕捉输入与自建输入；平台上做好的动作（热键）与风格化标记（表情文件或自建输入）由 Amaidesu 登记后按名字触发。

首次连接时 VTS 会弹窗请求插件授权，同意后 token 保存在 `data/vts_token.txt`，之后断线自动重连、不再弹窗。

### 一、在 Amaidesu 里启用

```toml
[platform]
enabled = ["vts"]
```

启动 Amaidesu，切到 VTube Studio 窗口，在弹出的插件授权对话框里点同意。连接与模型变化由 Amaidesu 按固定周期在后台检查：断了自动重连，连上后自动核对健康状况、是否换了模型。

### 二、换模型需要重新配置吗

一般不需要：

- VTS 自带的捕捉输入（头部角度、眼睛开合、眉、嘴角、张嘴等）与 VBridger 那组自建输入（`JawOpen`、`MouthFunnel`、`MouthPucker`、`MouthPressLipOpen`、`MouthShrug`、`BrowInnerUp`、`EyeSquintL/R`、`BodyAngleX/Y/Z`、`BodyPositionX/Y/Z`）全部由 Amaidesu 逐帧写入。
  VTS 里没有的输入由程序按同样的名字与范围自动补建。约稿里"支持 VBridger"的模型认的就是这些名字。
- 模型作者做模型时已经把这些输入映射到模型参数上，接了哪些就动哪些。在 VTS 界面里换模型后，程序检测到模型变化，会自动重新读取新模型的热键清单与输入范围。
- "输入写入成功"和"模型上看得出效果"是两回事：模型作者把哪些输入接到了哪个部位，VTS 的接口查不到，没接的输入写了也没效果。

### 三、按观感校准

三个校准项（`[platform.vts]` 的 `eye_open_rest` / `mouth_smile_neutral` / `brow_neutral`）：同一个输入值在不同模型上的含义不一样。比如实测桃濑日和的"眼睛开合"输入 1.0 已是瞪到最大，正常睁眼约 0.53。

眼睛显得瞪着就把 `eye_open_rest` 调小，显得困就调大。三项都可以在[形象调校页](../architecture/avatar-platform.md#形象调校页)上看着模型实时调。

VTS 的眼球左右输入与头部左右转输入方向相反（两者同为正时，模型头转向画面右边、眼球转向左边），Amaidesu 的驱动换算时已把视线左右取反，"看向某处"时头和眼朝同一边，不需要配置。

### 四、身体动作与热键

站姿、叠加动作、手势由面捕合成器统一调度；VTS 侧在 `[platform.vts.body_hotkeys]` 登记，**默认不登记**，支持两种写法：

```toml
[platform.vts.body_hotkeys]
lean_in = "LeanForward.exp3.json"    # 以 .exp3.json 结尾：模型的表情文件（不依赖热键名）
hands_front = "HandsFront.exp3.json"
cheer = "Cheer.exp3.json"
wave = "Wave"                        # 其余是 VTS 热键名：适合 .motion3.json 动画
```

- **表情文件型**（`.exp3.json` 结尾）：适合把姿势、手部动作做成表情开关的 Live2D 模型。站姿互斥切换，回到普通站姿或断开时自动关掉上一个文件；手势与叠加动作开启片刻后自动关闭；当前模型缺这个文件时启动日志里点名并跳过。
- **热键型**（其余字符串）：适合用 `.motion3.json` 做成动画的模型——在 VTS 里给站姿绑“换待机动画”的热键、给手势绑“播动画”的热键，再按热键名登记。

如果模型里还有不适合跟情绪自动切、但希望主播玩梗或整活时主动点名的 `.exp3.json` 彩蛋（例如变身、特殊坏笑），可以登记到 `[platform.vts.expression_actions.<动作名>]`：

```toml
[platform.vts.expression_actions."变身彩蛋"]
file = "EasterEgg.exp3.json"
description = "少见整活彩蛋，玩梗时偶尔用"
hold_ms = 6000
```

这类动作会自动放进主播的 `avatar_act` 目录并带上说明，彼此互斥且到点自动关闭恢复，无需在 VTS 里手填热键名。模型自带的表情开关热键（`ToggleExpression` / `RemoveAllExpressions`）不会自动暴露到动作目录，避免触发后一直卡在脸上或占用说话口型；需要主动触发的 `.exp3.json` 统一登记在 `expression_actions` 中。

### 五、风格化标记（漫符）

动漫模型常画好一些漫符：脸红、眼泪、汗滴、黑线、生气符号、惊吓符号、爱心眼、星星眼、阴影脸。面捕捕捉不到它们，ARKit 里也没有，由 Amaidesu 自己定名并按动漫惯例挂默认配方：害羞脸红、哭有泪、生气冒青筋、无语出黑线，强弱乘情绪强度。

模型上有哪些、对应什么，在 `[platform.vts.markers]` 登记，没登记的不发：

```toml
[platform.vts.markers]
tears = "EyesCry.exp3.json"   # 以 .exp3.json 结尾：模型的表情文件
anger = "SignAngry.exp3.json"
blush = "Blush"               # 其余是 VTS 输入名：逐帧写 0~1
```

- **表情文件型**：有回差防抖——值升过打开线才显示、落过关断线才收，在门限附近不会闪烁；淡淡的难过不会掉泪，哭才会。淡入淡出由 VTS 自己做。连上和换模型时程序会读一遍当前模型的表情文件清单，登记了但模型上没有的会在日志里点名并跳过。
- **输入型**：适合模型作者把漫符做成 0~1 参数的情况（约稿时建议这么做，能随表情渐入渐出）。VTS 里没有这个输入时程序按名字补建，再在 VTS 的模型设置里把它接到对应参数上。

VTS 自带的 akari 模型就带着眼泪（`EyesCry`）、爱心眼（`EyesLove`）、生气符号（`SignAngry`）、惊吓符号（`SignShock`）四个表情文件，可以照上面的写法试。

### 常见问题

| 现象 | 原因与处理 |
|---|---|
| 形象停在半闭眼 | VTS 停止注入后会一直保持最后收到的值；正常情况下 Amaidesu 断开前会先发一帧静止姿态收尾，进程被强杀时需手动在 VTS 里复位 |
| 反复弹授权窗 | token 失效或被删（`data/vts_token.txt`）；删掉文件重走一次授权即可 |
| 表情、眨眼写了没效果 | 模型没把该输入接到参数上，对照第二步检查模型映射 |
| 眼睛瞪着或犯困 | 调校准项 `eye_open_rest`（见第三步） |

## Warudo

### 它是怎么连起来的

两条通道：

- **面捕数据**（UDP，默认本机 49983 端口）：Amaidesu 的面捕合成器按配置帧率逐帧推进，按 iPhone 面捕 App **iFacialMocap** 的格式发出 ARKit 的 52 个表情系数、头部转角与位置、眼球转角。
  Warudo 自带 iFacialMocap 接收器，把 Amaidesu 当成一部正在抓脸的 iPhone，表情、眨眼、眼神、点头、口型都从这里来。
  身体前倾、后缩（开心时往前凑、受惊时往后缩）写在头部位置里，和真人身子一动头就跟着平移一样，Warudo 按头部动作自己带动身体。
- **蓝图通道**（WebSocket，默认 19190 端口）：Amaidesu 发一条条"动作名 + 数值"，比如 `body_stance_hands_front = 1`、`marker_tears = 0.8`。
  Warudo 这边靠**蓝图**接收：蓝图是 Warudo 场景里的节点图，一个节点收到某个动作名，就去播一段动画或改一个形状。
  只用来做身体动作（换站姿、摇一下身体、挥手这类面捕数据装不下的全身动作）、抛鱼和风格化标记（脸红、眼泪这类漫符）。

模型怎么把 ARKit 系数落到自己的形状上，在 Warudo 的面捕设置里调，和真人用 iPhone 面捕时一样。

### 一、在 Warudo 里准备角色

1. 把模型文件（`.vrm`）放进 Warudo 数据目录下的 `Characters` 文件夹。数据目录可以从 Warudo 菜单的"打开数据文件夹"（Open Data Folder）进入。
2. 在场景里选中角色，"来源"选刚放进去的模型；第一次打开 Warudo 时也可以跟着新手引导完成这一步。
3. **保存场景**。后面生成蓝图要从场景文件里读出这个角色，场景文件在数据目录的 `Scenes` 文件夹里，默认叫 `DefaultScene.json`。

### 二、在 Warudo 里接上面捕

1. 在角色的动作捕捉设置里，面部捕捉选 **iFacialMocap**，Warudo 会在场景里加一个 iFacialMocap Receiver（接收器）。接收器配置页里的输入端口默认是 49983，与 Amaidesu 一致。
2. 面部捕捉设置里的形状映射（Configure BlendShapes Mapping）按模型选：模型带 ARKit 的 52 个形状（"完美同步"）选 ARKit；只有 VRM 标准表情的选 VRM。
   表情做在自定义形状上的模型（例如麦麦），给模型补上 ARKit 形状最省事，或者在这里逐项把 ARKit 系数接到模型的形状上。
3. 关掉 Warudo 自带的音频口型（用麦克风声音驱动嘴的功能）：嘴的开合已经在面捕数据里，两边会抢着控制嘴。
4. 面部捕捉设置里的"启用头部和身体运动"（Enable Head and Body Movements）选是；自动眨眼、自动眼动、自动头部动作（Idle Head Animation）关掉——这些 Amaidesu 已经在做，两边叠在一起会乱。
5. 姿态捕捉（身体追踪）选无：Amaidesu 不发身体追踪数据。身体跟着头转、前倾后缩由 Warudo 按头部动作带出，幅度在接收器的 Body Movement Intensity、Body Rotation Type 里调。
   手臂和整体的姿势由身体动作蓝图播 Warudo 自带的动画（见第四步），呼吸和站着时的轻晃也在这些待机动画里。
6. Amaidesu 启动后（见第五步）在接收器上点一次校准（Calibrate），校准时形象正看镜头。

头和眼的左右如果反了（Amaidesu 让她往弹幕区看，她看向另一边），勾上接收器的镜像（Mirrored Tracking）。

### 三、在 Amaidesu 里启用 Warudo

在 `config/avatar.toml` 的启用名单里加上 `warudo`：

```toml
[platform]
enabled = ["warudo"]          # 同时用 VTS 就写 ["vts", "warudo"]
```

面捕数据默认发往本机 49983 端口（`tracking_host` / `tracking_port`），蓝图通道默认本机 19190 端口，都与 Warudo 默认设置一致，一般不用改。

模型上画了漫符（脸红、眼泪、汗滴……）的，在 `[platform.warudo.markers]` 登记对应的形状名，哭、害羞、生气时会自动出现：

```toml
[platform.warudo.markers]
tears = "Tears"           # 标记名 = 模型上的形状名
blush = "cheek_red"
```

标记名只能用规定的几种（blush、tears、sweat、gloom、anger、shock、heart_eyes、star_eyes、shadow），写错时启动会报错并列出合法名单。

### 四、生成并导入蓝图

在项目根目录运行（`--scene` 指向第一步保存的场景文件）：

```
uv run python scripts/warudo_blueprints.py --scene "<Warudo 数据目录>/Scenes/DefaultScene.json"
```

脚本在 `data/warudo_blueprints/` 下生成：

| 蓝图 | 作用 |
|---|---|
| Amaidesu 身体动作 | 站姿（双手放在身前、单手叉腰、挠后脑勺、思考……）、叠加动作（左右摇一下身体、仰头笑）、手势（挥手、双手挥、指一下、举拳庆祝）；用 Warudo 自带的 AGIA 动画库，任何人形模型都能用 |
| Amaidesu 风格化标记 | 登记了风格化标记才生成：每个标记一个入口，把收到的值写到对应形状上。标记做成 VRM 自定义表情的，加 `--mode vrm` |

打开 Warudo 的蓝图页，用"导入蓝图"逐个导入。注意：

- **蓝图是按角色的内部编号找角色的。** 删过或重新添加过角色，编号就会变，旧蓝图会找不到角色、什么都不动。换了角色或换了场景，都要先保存场景，再带 `--scene` 重新生成、删掉旧的 Amaidesu 蓝图再导入。
- 改了风格化标记的登记，也要重新生成并导入。
- 以前版本生成过"Amaidesu 表情""Amaidesu 口型""Amaidesu 眨眼与移眼"三个蓝图的，删掉它们：脸已经改由面捕数据驱动。
- 以前版本生成过"Amaidesu 头部动作与站姿"的，也删掉：点头、摇头已由面捕数据做，站姿改由"Amaidesu 身体动作"自动换。

### 五、试发检查与启动

保持 Warudo 打开，先不启动 Amaidesu，运行：

```
uv run python scripts/warudo_blueprints.py --probe ws://localhost:19190
```

脚本把站姿、叠加动作、手势、风格化标记各发一遍，每项停顿一下（`--hold` 可整体放慢一倍），最后回到普通站姿；终端里会打印正在发哪一项、播的是哪段动画，对着画面看就行。

然后启动 Amaidesu：面捕数据一发出，形象就开始眨眼、看来看去，说话时嘴跟着语音动、表情跟着情绪变；蓝图通道 Warudo 后开也没关系，Amaidesu 每隔几秒重连。

站姿跟着情绪自己换，说话时偶尔摇一下身体或仰头笑，来礼物时挥手；主播用 `avatar_act` 做的动作里会多出挥手、指一下这类手势和抛鱼。

后续想调整时：

- 觉得某个动作和模型不搭，在 `[platform.warudo.body_animations]` 里换成 Warudo 自带的别的动画（写 AGIA 下的相对路径即可，如 `hands_front = "01_Idles/AGIA_Idle_energetic_02_right_hand_piece"`），改完重新生成并导入蓝图。
- 想换的是"哪个情绪摆哪个站姿"，改 `[tracking].body_stances`，不用重新生成。
- 想让她用自己做的蓝图动作，在 `[platform.warudo.action_catalog]` 里登记"动作名 = 说明"，蓝图里用"收到 WebSocket 动作"节点按这个名字接收（数据类型选整数）。

### 常见问题

| 现象 | 原因与处理 |
|---|---|
| 形象一动不动 | 角色的面部捕捉没选 iFacialMocap，或接收器端口不是 49983；Warudo 和 Amaidesu 不在同一台电脑时，`tracking_host` 改成 Warudo 那台的地址 |
| 头会动，表情不动 | 形状映射没对上：模型没有 ARKit 形状却选了 ARKit，改选 VRM 或补形状 |
| 嘴一直微张 | 对没有 ARKit 形状的模型套用了 ARKit 映射；在形状映射里把 `jawOpen` 等的阈值调高，或给模型补 ARKit 形状 |
| 站姿、手势不动 | 蓝图里的角色编号和场景对不上：保存场景，带 `--scene` 重新生成，删掉旧的 Amaidesu 蓝图后再导入 |
| 站姿换得太勤或太少 | 形象调校页"身体"一组：调持续多久才换（`body_stance_settle_ms`）、换上后至少停多久（`body_stance_hold_ms`）；全关用 `body_enabled` |
| 嘴的动作很乱 | Warudo 自带的音频口型没关，两边在同时控制嘴 |
| 眼珠几乎不动 | 有的模型眼球骨骼转动范围小，在接收器里调大 Eye Movement Intensity |
| 身体前倾后缩太明显或看不出来 | 接收器里调 Head Movement Intensity（头部平移倍数）和 Body Movement Intensity（身体跟随程度） |
| 抛鱼没反应 | 抛鱼依赖场景里另外做的蓝图和一个第三方插件，脚本不生成 |

## VRChat

VRChat 通过 OSC（一种基于 UDP 的消息协议）接收外部程序的消息：Amaidesu 发到本机 9000 端口。VRChat 的 OSC 能写的东西有限：

- **官方眼动输入**：任何形象都认，Amaidesu 用它让形象眨眼、看来看去；
- **形象作者自定义的参数**：每个形象各不相同，Amaidesu 用它写面捕参数（做了面捕的形象）、风格化标记和动作；
- **头顶聊天框**：与形象无关，Amaidesu 用它显示主播说的话；
- 口型、手势、头部转动这类内置部分都是只读的，外部程序改不了。

### 一、打开 VRChat 的 OSC

在 VRChat 里打开动作菜单（Action Menu），进入"选项 → OSC"，把 OSC 设为启用。

### 二、在 Amaidesu 里启用 VRChat

```toml
[platform]
enabled = ["vrchat"]
```

地址端口默认是本机 9000，与 VRChat 默认设置一致。

### 三、头顶聊天框

默认开启：主播说的每句话会同步显示在形象头顶的聊天框里，和字幕显示的是同一句。

VRChat 限制单条 144 字（平台硬限制，外部协议事实），超出会截断；两条之间有最小发送间隔（`chatbox_min_interval_ms`），说得太快时只显示最新的一句。

不想要的话，在 `[platform.vrchat]` 里设 `chatbox_enabled = false`。

### 四、动作

默认动作表对应 VRChat SDK 默认模板里的 `VRCEmote` 参数：挥手、鼓掌、指向、欢呼、跳舞、后空翻、悲伤、倒地。其中第 7、8 项（悲伤、倒地）的取值是按菜单顺序推定的，用的时候请对照一下。

触发后过一小段时间把参数写回 0，鼓掌、跳舞这类会循环的动作靠这一步停下。

来礼物挥手、主播点名"指一下"这类手势也走动作表：`body_emotes` 默认把挥手、双手挥对到 Wave，指一下对到 Point，举拳庆祝对到 Cheer。

改了动作表的，对不上的手势在 VRChat 上跳过（启动日志里有警告），按需改 `body_emotes`。换站姿 VRChat 没有对应的做法，不做。

如果你的形象没有 `VRCEmote`，或者动作做在别的参数上：

1. 在 VRChat 里换上这个形象，VRChat 会把它的参数清单写到本机 `%LOCALAPPDATA%Low\VRChat\VRChat\OSC\<用户ID>\Avatars\<形象ID>.json`；
2. 在清单里找到控制动作的参数名和取值；
3. 在 `[platform.vrchat]` 里改 `emote_parameter`（参数名）和 `emotes`（动作名 = 取值）。

### 五、口型

VRChat 会按麦克风收到的声音自己算口型，任何形象都适用，Amaidesu 不需要额外配置。做法是让语音进到 VRChat 的麦克风：

1. 装一个虚拟声卡（例如 VB-CABLE）；
2. Amaidesu 的语音从系统默认输出设备播出，把系统默认输出设为虚拟声卡的输入端；
3. VRChat 的麦克风选虚拟声卡的输出端；
4. 自己还想听到声音的话，在系统声音设置里对虚拟声卡开启"侦听此设备"。

### 六、眼睛与表情

- **眼睛**：任何形象都会跟着 Amaidesu 眨眼、看镜头、瞥弹幕区。VRChat 超过 10 秒收不到眼动数据会交还自带的自动眨眼，Amaidesu 关掉后形象照常。
- **表情**：只有做了面捕参数的形象会动。VRChat 圈里给形象接面捕的通行做法是 VRCFaceTracking，参数名形如 `FT/v2/JawOpen`、`FT/v2/MouthSmileLeft`；用这类模板做的形象，主播说话时表情跟着情绪变、嘴角和眉毛都会动。
  参数名前缀不是 `FT/` 的，在 `[platform.vrchat]` 里改 `face_tracking_prefix`；不想写脸就设 `face_tracking_enabled = false`。
- **风格化标记**：形象作者另做了脸红、眼泪这类参数的，在 `[platform.vrchat.markers]` 登记，比如 `tears = "Tears"`（标记名 = 参数名，参数类型用浮点）。

想核对形象有哪些参数，看第四步说的参数清单文件。

## 表情差分立绘

不想搭 3D 模型时，可以拿一组表情差分图当形象：每个情绪一张图，形象跟着当前情绪换图。眨眼、口型、头部微动这些逐帧效果没有，但换图时机和语音对得上，适合切片立绘。

### 一、准备差分图

- 一个目录放一套图，每个情绪一张，**文件名就是情绪名**：`neutral.png`、`happy.png`、`angry.png`、`speechless.png`……
- 全部情绪名（小写英文）：`neutral`、`happy`、`sad`、`angry`、`surprised`、`scared`、`disgusted`、
  `shy`、`embarrassed`、`confused`、`love`、`excited`、`smug`、`serious`、`tired`、`crying`、`speechless`。
- 支持 `png` / `jpg` / `jpeg` / `webp`；某张缺了自动回退到 `neutral` 那张，所以至少要准备 `neutral`。
- 建议所有图同一画布尺寸、同一构图，换图时才不跳。

### 二、在 Amaidesu 里启用

```toml
# config/avatar.toml
[platform]
enabled = ["expression_sheet"]

[platform.expression_sheet]
# 差分图目录的绝对路径
image_dir = "D:/live2d/差分图"
```

改完**重启 Amaidesu** 生效（目录只在启动时读一次）。面捕合成器默认开启，表情由它决定；如果把 `[tracking]` 的 `enabled` 关掉，形象不再被逐帧驱动，差分图会一直停在 `neutral`。

### 三、显示到直播画面

控制台「小部件」页选「差分立绘」，复制页面网址（路径是 `/widget/expression_sheet`），在直播软件里添加一个浏览器源指向它，推荐 1920×1080、背景透明。小部件按固定节奏向 Amaidesu 轮询"现在该显示哪张图"。

### 四、换图节奏

- 跟着面捕合成器此刻的主表情：主播这句话带什么情绪，就换到对应那张图。
- 语音开始播放才换图，播完停一会儿再回落——不会话还没出口就先变脸。
- 同类表情只延长、不重来；惊、怕这类强情绪可以打断当前表情。
- `avatar_act` 的"保持表情"立即生效，用来演"假装生气一会儿"这类梗。

### 五、常见问题

| 现象 | 原因 |
|------|------|
| 一直显示同一张 | `image_dir` 没配或配错；目录里缺这个情绪的图（会回退 `neutral`）；`[tracking]` 的 `enabled` 被关掉了 |
| 工具页显示连接失败 | 目录不存在，或一张图都没扫到；按页面提示检查 `image_dir` |
| 直播软件里是空白 | 浏览器源地址不对；先在浏览器里直接打开小部件网址确认能显示 |
| 换图比声音慢半拍 | 设计如此：语音真正开始播放才换图，避免说话前先变脸 |
