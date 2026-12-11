# 玻璃微颗粒检测参考资料阅读指南

本目录汇总了 **10 篇 KLA / 日立高新（Hitachi High-Tech）/ Lasertec 核心授权美国专利** 与 **5 篇公开技术论文 / 工程白皮书**，均围绕本项目「16K 线阵相机 + 透明玻璃（1 mm 厚，两面检 30 µm 颗粒）+ 边缘筛选 + 电脑端复核分类」的真实工程瓶颈筛选（对应 [detection_plan.md](../design/detection_plan.md)）。

---

## 一、推荐阅读顺序（由浅入深，先论文/白皮书再专利）

### 第一阶段：光学搭建与明/暗场选型（马上指导 M2 / M3 实验）
1. [EdmundOptics_2024_Linescan_Illumination_Whitepaper.pdf](./papers/EdmundOptics_2024_Linescan_Illumination_Whitepaper.pdf)  
   先建立线阵相机打光的直觉（背光透射、低角度暗场、同轴/斜射明场如何影响透明物体与微颗粒对比度），对应方案第 2.3–2.5 节。
2. [Lumina_2019_Optical_Inspection_Transparent_Materials.pdf](./papers/Lumina_2019_Optical_Inspection_Transparent_Materials.pdf)  
   透明材料的多种光学成像模式（暗场散射、斜率/透射偏折、偏振与反射率），直观理解透明玻璃屑和划痕、内部包裹体怎么显形。
3. [HitachiReview_2006_Unpatterned_SSIS_r2006_02_106.pdf](./papers/HitachiReview_2006_Unpatterned_SSIS_r2006_02_106.pdf)  
   无图形镜面基板扫描表面检测系统（SSIS）的经典综述：看懂光学散射检测与颗粒/缺陷分类的基本工程框架。
4. [HitachiReview_2003_Darkfield_Classification_Sizing_r2003_03_106.pdf](./papers/HitachiReview_2003_Darkfield_Classification_Sizing_r2003_03_106.pdf)  
   侧重暗场下**颗粒与划痕分类（DFC）**以及**基于光强与标准微球的等效粒径标定**，可直接对照方案第 2.4、5.4、6.1 节。
5. [HitachiReview_2006_Darkfield_HighSpeed_r2006_02_105.pdf](./papers/HitachiReview_2006_Darkfield_HighSpeed_r2006_02_105.pdf)  
   高速高灵敏度暗场检测系统的工程综述（光路与吞吐权衡补充阅读）。

### 第二阶段：系统流水线与板上/电脑端算法（直接指导 M4 / M5 开发）
6. [Hitachi_US8005292B2_TwoStage_Candidate_Offline_Class.pdf](./patents/Hitachi_HighTech/Hitachi_US8005292B2_TwoStage_Candidate_Offline_Class.pdf)  
   **和本项目架构 1:1 对应**：先在线快速提取缺陷候选，再把包含候选的**局部小图（partial image）**送出去异步/离线做精细判别与分类（对应决策 D002 和方案第 4.3、7 节）。
7. [KLA_US8260035B2_Threshold_Determination.pdf](./patents/KLA/KLA_US8260035B2_Threshold_Determination.pdf)  
   如何在检测前系统化地从多组候选阈值中评估、选定阈值，指导 M4 用真值样片自动扫参（对应方案第 5.1、6.2 节）。
8. [KLA_US10533953B2_Noise_Boundary_Threshold.pdf](./patents/KLA/KLA_US10533953B2_Noise_Boundary_Threshold.pdf)  
   基于像素亮度与噪声统计边界自动划定检测阈值，解决人工拍脑袋定阈值不稳、背景漂移漏检/误报问题（对应方案第 5.1、5.2、5.5 节）。
9. [Hitachi_US8437534B2_BinaryTree_Defect_Classifier.pdf](./patents/Hitachi_HighTech/Hitachi_US8437534B2_BinaryTree_Defect_Classifier.pdf)  
   基于候选特征构建**二叉树分类器**，思路简洁、解释性强、运算极轻，适合迁移到方案第 5.4 节和 `host/detect/detect_v1.py` 的规则/轻量化分类。

### 第三阶段：透明玻璃光学难点与进阶优化
10. [KLA_US7068363B2_Unpatterned_Darkfield_Collector.pdf](./patents/KLA/KLA_US7068363B2_Unpatterned_Darkfield_Collector.pdf)  
    无图形表面散射光的多分区分角度收集设计，理解为什么不同方位/仰角散射能把真颗粒与表面微粗糙噪声分开。
11. [KLA_US7782452B2_Simultaneous_BF_DF_Inspection.pdf](./patents/KLA/KLA_US7782452B2_Simultaneous_BF_DF_Inspection.pdf)  
    明场（BF）+ 暗场（DF）双通道同步检测架构，可用于对照评估方案第 2.3–2.4 节“明暗场选型或两场交替备选”。
12. [Hitachi_US8189185B2_Scratch_vs_Particle_Angle_DF.pdf](./patents/Hitachi_HighTech/Hitachi_US8189185B2_Scratch_vs_Particle_Angle_DF.pdf)  
    利用低角度与高角度散射光强差异区分划痕与颗粒（为将来若需升级双角度打光或侧光角度优化提供物理依据）。
13. [Lasertec_US7907270B2_Transmitted_Reflected_TDI_LineScan.pdf](./patents/Lasertec/Lasertec_US7907270B2_Transmitted_Reflected_TDI_LineScan.pdf)  
    针对透光基板的**透射 + 反射 + TDI 线阵传感器**同步检测与信号分离思想（本项目相机也支持 TDI，参考方案第 2.5 节）。
14. [Lasertec_US9588421B2_Transparent_Film_Darkfield_Scatter.pdf](./patents/Lasertec/Lasertec_US9588421B2_Transparent_Film_Darkfield_Scatter.pdf)  
    透明介质上检测异物/颗粒时的暗场杂散光控制：透射光穿过透明体后怎样避免背景反射/散射淹没微小颗粒信号（对应 M2/M3 暗场遮光与消光板布置）。
15. [Lasertec_US8760642B2_Parallel_Autofocus_LineScan.pdf](./patents/Lasertec/Lasertec_US8760642B2_Parallel_Autofocus_LineScan.pdf)  
    线扫描采集与自动对焦并行思路，可帮助理解为什么本项目对玻璃高度波动（±65 µm 景深，方案第 2.2 节）如此敏感及机械/光学应对方向。

---

## 二、完整文件清单与项目迁移映射

### 1. 公开论文与工程白皮书（`papers/`）

| 文件名 | 出处 / 年份 | 核心内容 | 可迁移模块（对应 `detection_plan.md`） | 阅读注意 / 局限 |
|---|---|---|---|---|
| [EdmundOptics_2024_Linescan_Illumination_Whitepaper.pdf](./papers/EdmundOptics_2024_Linescan_Illumination_Whitepaper.pdf) | Edmund Optics (2024) | 线扫相机明场、暗场、背光几何布置与亮度权衡 | 第 2.3–2.5 节：M2 线光源选型、明场背光准直度 vs 低角度暗场布置 | 偏工程通识，无具体玻璃缺陷定量算法 |
| [Lumina_2019_Optical_Inspection_Transparent_Materials.pdf](./papers/Lumina_2019_Optical_Inspection_Transparent_Materials.pdf) | AVS TFUG / Lumina (2019) | 透明基板暗场、斜率/折光、反射、偏振四模态对比 | 第 2.3–2.4 节：理解透明玻璃屑在明场折射偏转与暗场边缘散射成像差异 | 为会议幻灯片资料，重点看对比图与光学几何 |
| [HitachiReview_2006_Unpatterned_SSIS_r2006_02_106.pdf](./papers/HitachiReview_2006_Unpatterned_SSIS_r2006_02_106.pdf) | Hitachi Review (2006) | 无图形表面激光散射检测（SSIS）与光学缺陷分类 | 第 1、2.3、5.4 节：无图形表面颗粒/划痕/缺陷体系概念建立 | 硬件为激光点扫旋转台，仅迁移检测/分类概念 |
| [HitachiReview_2003_Darkfield_Classification_Sizing_r2003_03_106.pdf](./papers/HitachiReview_2003_Darkfield_Classification_Sizing_r2003_03_106.pdf) | Hitachi Review (2003) | 暗场缺陷分类（DFC）与基于标准微球/SEM 的粒径标定 | 第 2.4、3、6.1 节：如果选暗场，尺寸不能直接数像素，需按亮度曲线标定 | 原文用标准硅片微球标定，迁移时需用样片 C/B 做玻璃版标定 |
| [HitachiReview_2006_Darkfield_HighSpeed_r2006_02_105.pdf](./papers/HitachiReview_2006_Darkfield_HighSpeed_r2006_02_105.pdf) | Hitachi Review (2006) | 高速暗场检测灵敏度与吞吐量设计 | 第 4 节：理解高速流水线下信噪比与吞吐平衡 | 原场景含图形对比，跳过图形对齐部分即可 |

### 2. KLA 核心专利（`patents/KLA/`）

| 文件名 | 专利号 | 核心思想 | 可迁移模块（对应 `detection_plan.md`） | 阅读注意 / 局限 |
|---|---|---|---|---|
| [KLA_US8260035B2_Threshold_Determination.pdf](./patents/KLA/KLA_US8260035B2_Threshold_Determination.pdf) | US8260035B2 | 对同一采样信号系统化地扫描多个候选阈值，依据差值分布自动确定最优阈值 | 第 5.1、6.2 节：`verify/V4` + `detect_v1.py` 在真值样片上扫参定 `k` 和 `rel` | 重点看阈值候选评估流程，硬件光路部分可略读 |
| [KLA_US10533953B2_Noise_Boundary_Threshold.pdf](./patents/KLA/KLA_US10533953B2_Noise_Boundary_Threshold.pdf) | US10533953B2 | 用局部灰度与噪声统计分布建立“噪声边界阈值”，兼顾弱信号召回与误报压制 | 第 5.1、5.2、5.5 节：理解“逐列均值 + `k×sigma` 噪声边界”与亮/暗双侧非对称噪声处理 | 原文以多 Die（Chip）对齐为背景；**只迁移其噪声边界自适应建模思想**，把“多 Die 同位像素统计”类比为本项目“同列多行干净背景统计” |
| [KLA_US7068363B2_Unpatterned_Darkfield_Collector.pdf](./patents/KLA/KLA_US7068363B2_Unpatterned_Darkfield_Collector.pdf) | US7068363B2 | 面向无图形表面的暗场收集光学与分段探测（不同角度收集散射光） | 第 2.3、2.4 节：暗场打光角度与相机接收角设计思路 | 硬件使用定制收集镜与多段探测器，不可直接照搬硬件，重点学散射角度选择 |
| [KLA_US7782452B2_Simultaneous_BF_DF_Inspection.pdf](./patents/KLA/KLA_US7782452B2_Simultaneous_BF_DF_Inspection.pdf) | US7782452B2 | 双通道同时采集明场与暗场图像，结合两通道特征区分不同缺陷 | 第 2.3、2.4 节：明暗场互补原理，以及相机双场交替备选方案的价值评估 | 本项目目前只有一台单线相机，理解双通道互补原因即可，主线先在明场/暗场中二选一 |

### 3. 日立高新（Hitachi High-Tech）核心专利（`patents/Hitachi_HighTech/`）

| 文件名 | 专利号 | 核心思想 | 可迁移模块（对应 `detection_plan.md`） | 阅读注意 / 局限 |
|---|---|---|---|---|
| [Hitachi_US8005292B2_TwoStage_Candidate_Offline_Class.pdf](./patents/Hitachi_HighTech/Hitachi_US8005292B2_TwoStage_Candidate_Offline_Class.pdf) | US8005292B2 | **在线高速提取候选 + 截取局部小图（partial image）送离线/异步模块做精细检测与分类** | **决策 D002、第 4.3 节、第 7 节**：与本项目“ZCU102 板上 NEON 快筛 + 回传 48×48 小块给电脑复核分类”完全同构 | 原文前端含图像存储/比对，重点看“两级拆分 + 局部切片异步处理”架构图与数据流 |
| [Hitachi_US8189185B2_Scratch_vs_Particle_Angle_DF.pdf](./patents/Hitachi_HighTech/Hitachi_US8189185B2_Scratch_vs_Particle_Angle_DF.pdf) | US8189185B2 | 利用低角度检测通道与高角度检测通道的光强大小关系区分**划痕**与**颗粒** | 第 2.3、5.4 节：理解不同缺陷在低角度照明/散射下的响应差异 | 单相机只有单个视角，无法同时采集高低两路散射；可用来指导调整低角度暗场灯的入射角以抑制划痕或凸显颗粒 |
| [Hitachi_US8437534B2_BinaryTree_Defect_Classifier.pdf](./patents/Hitachi_HighTech/Hitachi_US8437534B2_BinaryTree_Defect_Classifier.pdf) | US8437534B2 | 提取缺陷特征后，用**二叉树结构分类器**逐层划分缺陷类别 | 第 5.4 节、`host/detect/detect_v1.py`：把现有拍脑袋写的规则树（面积 / 长短轴比 / 边缘宽度）升级为基于实测数据构造的决策树 | 算法直接可迁移，先在电脑端 `host/detect/` 用实拍 48×48 小块训练/定树节点 |

### 4. Lasertec 核心专利（`patents/Lasertec/`）

| 文件名 | 专利号 | 核心思想 | 可迁移模块（对应 `detection_plan.md`） | 阅读注意 / 局限 |
|---|---|---|---|---|
| [Lasertec_US7907270B2_Transmitted_Reflected_TDI_LineScan.pdf](./patents/Lasertec/Lasertec_US7907270B2_Transmitted_Reflected_TDI_LineScan.pdf) | US7907270B2 | 针对透明/半透明基板，使用 TDI/线阵传感器同时获取透射与反射图像并做差/分离 | 第 2.3–2.5 节：线阵相机 + 透射照明的信号分析，以及 TDI 积分在线扫中的用法 | 本项目相机自带 `TDIStage`（最大问题是没有编码器时易糊），先看懂透射成像光路分离部分 |
| [Lasertec_US9588421B2_Transparent_Film_Darkfield_Scatter.pdf](./patents/Lasertec/Lasertec_US9588421B2_Transparent_Film_Darkfield_Scatter.pdf) | US9588421B2 | 透明薄膜（Pellicle）暗场散射检测异物：如何收集透明体表面颗粒散射，同时避免透射光打到后方器件产生杂散光干扰 | 第 2.3 节：玻璃也是两面透光的透明平板，如果做低角度暗场，**玻璃下方/背景必须做黑色吸光陷阱（光阱）**，否则底面杂散反射会拉高背景噪声 | 原文用于 EUV 薄膜，光阑和吸光/避光几何设计非常值得 M2/M3 搭暗场时借鉴 |
| [Lasertec_US8760642B2_Parallel_Autofocus_LineScan.pdf](./patents/Lasertec/Lasertec_US8760642B2_Parallel_Autofocus_LineScan.pdf) | US8760642B2 | 线扫过程中并行采集缺陷信号与离焦误差信号以闭环控制物镜焦距 | 第 2.2 节：理解高倍率窄景深（本项目 ±65 µm）下基板起伏的严峻性 | 本项目暂不改电动调焦硬件，主要作为判断“机械平面度做不够时为什么需要离焦补偿”的工程参照 |

---

## 三、高效读专利的 3 个小技巧

1. **跳过 `Claims`（权利要求书）**：权利要求是为了法务卡位写的长难句，学技术只需要看：
   - **第 1 页 `Abstract` + 附图（`FIG. 1`, `FIG. 2`...）**：一眼看懂光路图和算法框图；
   - **`Background of the Invention`**：看原作者到底在解决什么工程痛点（噪声漂移、划痕误报、背景杂散光、算力瓶颈）；
   - **`Detailed Description`**：挑对应某张核心附图（框图或算法流程图）的几段精读。
2. **用 `docs/design/detection_plan.md` 当“对照翻译”**：每读懂一个概念（比如噪声边界、局部小图异步分类、吸光陷阱），对照看看项目方案第几节已经在做、还缺哪一步实验验证。
3. **随时截图/贴段落提问**：读到哪一页、哪张图卡住，或者长英文句子/公式看不懂，直接把 PDF 文件名 + 页码 + 截图/段落贴回对话，我们按这个项目的上下文逐行拆解。
