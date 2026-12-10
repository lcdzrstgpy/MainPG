"""营销图的文字口径（唯一来源）。

三类文字必须分开对待，历史上三处各自维护导致互相打架：

1. 商品本体上的真实文字（钢印型号、织唛、洗水标、瓶身标签、刻字 LOGO）
   —— **属于产品结构，必须原位原样复刻**；
2. 挂在商品上的零售附件（吊牌、价签、条码贴、防盗扣、塑料袋）
   —— **必须移除**；
3. 模型自己新增的文字（标题、卖点、水印、UI、贴纸）
   —— **必须禁止**（文案由本地排版层绘制）。

任何提示词 / 质检判据都必须引用这里的常量，不要再各自写一套。
"""

from __future__ import annotations

KEEP_ON_PRODUCT = (
    "KEEP every marking that is physically part of the product — woven or sewn labels, "
    "care labels, size prints, engraved or embossed model numbers, printed logos, certification "
    "marks — reproduced at the same place, size and spelling as the reference"
)

REMOVE_RETAIL = (
    "REMOVE temporary retail materials such as price tags, barcode stickers, paper swing tags, "
    "security pins, packaging clips and poly bags. KEEP attached decorative charms, leather "
    "ornaments and functional hardware shown on the product, including parts that dangle"
)

NO_ADDED_TEXT = (
    "NO ADDED text of any kind — no headline, caption, slogan, badge, watermark, UI, price card "
    "or sticker rendered by the model"
)

TEXT_POLICY = f"{KEEP_ON_PRODUCT}. {REMOVE_RETAIL}. {NO_ADDED_TEXT}."
