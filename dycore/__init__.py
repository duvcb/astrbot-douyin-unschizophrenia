"""插件自带的抖音解析器（本地补丁(toolsmove_20261205)）。

原来是借 ``core/data/tools`` 里的 ``core.douyin``——那个目录是别的插件生态装进来的，
别人机器上通常没有，看视频就只能退到桥抓流，标题/作者也拿不到。
这里把 ``douyin/`` 和它依赖的 ``common/`` 一起搬进插件，包名改成 ``dycore``，
避免和 AstrBot 自己的 ``core`` 包同名抢 ``sys.path``。
"""
