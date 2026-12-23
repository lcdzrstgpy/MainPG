"""商品数据管理：产品处理/精选处理草稿池素材 + POD 定制上传素材的聚合视图。

只读聚合 + 资源导出/导入，不改动两个来源模块的写入路径：

- ``采集生图``：``product_processing_media_assets``（产品处理、精选处理共用同一套素材）
- ``pod生图``：``pod_customization_assets``（POD 定制上传的模板图与关联视图）

导出为 zip：``manifest.json`` + ``assets/<block>/<文件名>``；
导入支持同一格式的 zip（可只含 manifest + assets），按文件名 sha256 去重。
"""
