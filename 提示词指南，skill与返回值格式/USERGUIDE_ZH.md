# MOSS-Image-Base 提示词指南 · EPUB Illustrator 版

本指南用于撰写小说插图的场景提示词。按 EPUB Illustrator 当次请求提供的场景 ID、角色 ID、字段和所选风格填写，并补齐条件必填字段。制卡、选场景等其他阶段按当次任务的要求填写。

## 选画面和用词

- **语言**跟随项目中的用户要求。原指南建议优先用英文，也支持中文。画面里的招牌、便签等文字按场景需要保留原语言和字面内容。
- **全景**先写地点、时代、景别和主光，再补最能帮助读懂场景的物件、轮廓和色彩。沿用 `visual_context` 中有原文依据的信息。需要表现前工业城镇时，可用木框窗、石板街和旧石塔等可见细节。
- **构图**用左侧、右侧、前景、中景和背景说明元素关系。用门框、桌沿、道路等实物作参照。按当次 `cast` 的出镜 ID 分别写位置、朝向、动作和视线，使用请求给出的 `Person N` 指明互动对象。共用角色卡的多个个体分别安排可辨的站位。
- **非人形主体**根据角色卡描述安排姿态。可用相邻人物或物体表现尺度，例如巨型主体的肩部齐石拱门上沿。身体没有明确朝向或主体没有头部时，相应的镜头角度填 `not applicable`。
- **画风**用可见特征描述，例如柔和的边缘、干净的线条、平涂色块或偏低饱和的色彩。固定质量词、画师词和画风前后缀可在项目设置填写。
- **负向**结合本幕选几项可见问题。原指南中的 `bad anatomy`、`watermark` 和 `jpeg artifact` 可按需使用。多人交接场景可补 `fused hands` 或 `duplicate props`，有招牌的场景可补 `extra text` 或 `misspelled lettering`。

## 按项目所选风格写字段

| 项目风格 | 字段短例 |
| --- | --- |
| Danbooru 风格 | 共享 `positive` 写 `wide shot, wet stone street, wooden window frame, distant stone tower, soft overcast light`。人物 `position` 写 `left foreground`，身体与头部朝向分别填 `camera_view` 和 `head_view`。用逗号隔开短标签，难以用标签说明的互动可用短语。 |
| 高质量图文对齐 | 共享 `positive` 写 `A wet stone street leads toward an old tower, framed by a wooden window.`。人物 `action` 写 `Turns toward Person 2 and points at the tower.`。 |
| 结构化摘要 | 在共享 `positive` 内按行写，例如 `Setting: wet stone street and old tower`、`Camera: wide shot through a wooden window`、`Lighting: soft overcast light`。人物仍按各自的字段描述。 |

把共享环境、景别和光线放进 `positive`。把人物专属的角度、站位、动作和普通道具写进对应字段。关键道具、普通服装和衣柜选择按当次请求填写。采用「仅用原文或指定穿戴」时，补写的服装要带本幕原文依据。开启服装排除时，按最终构图区分穿着但在画外、实际没穿和不确定的单品。人物标签、固定外貌、选定服装和固定前后缀由程序拼接，示例只写本幕新增的画面信息。

## 画面里需要出现文字时

- 只在文字本身是剧情或构图重点时指定字样。写清文字载体、位置、对齐方向、层级和字形。另有装饰文字时，优先保证主要字样清楚。
- 保留原字、标点和预期换行。需要多行时，在相应字段字符串里体现行序和换行。
- 场景共有的招牌、告示和便签放进 `positive`。由人物拿着的普通物件写进对应 `props`。剧情关键物件使用当次请求要求的 `plot_items`。

**便签短例** · 共享 `positive` 可写 `Wide view of a refrigerator beside a kitchen counter. A handwritten note on the refrigerator door reads “记得买牛奶和鸡蛋！”`。在 `negative` 填 `duplicated note, misspelled lettering`。

**海报短例** · 共享 `positive` 可写 `Cream poster, large dark-blue title “EXPLORE” centered at the top, flat blue mountain silhouette in the lower center`。标题、副标题和图案用可见的位置、大小与相互关系表述。
