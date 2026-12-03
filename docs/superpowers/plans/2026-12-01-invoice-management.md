# Windows 本机发票管理实施计划

> 实施者：按用户选定的 subagent-driven-development 或 executing-plans 逐项执行。以下为待实施事项，而非已实现功能。

**目标：** 从 Skill 打开本机界面，把上传和文件夹投放的发票登记到同一本台账，按样例横向四拼，用户自行打印并单独确认报销。

**依据：** [设计规格](../specs/2026-12-01-invoice-management-design.md)。起点为 main 的 a63c6fb，只有项目说明，无既有应用或测试。建议 Python 3.11+、FastAPI/Uvicorn、SQLite、watchdog、pypdf/Pillow、openpyxl 和原生浏览器前端；安装时准备依赖，使用时无需网络。

## 全局约束与审查重点

- 代码与真实数据分离。默认根目录 D:/documents/发票管理；优先复用指定目录。所有自动化测试使用临时目录与合成票，不提交真实样例、台账或打印件。
- 运行时仅监听 127.0.0.1； API 根据记录 ID 取文件，验证根路径与重解析点，写请求验证来源及本机会话令牌。日志不含完整票面。
- 首次扫描只列候选，确认后登记；后续自动同步不再逐文件询问。登记不代表字段已核对。文件缺失或盘符离线只告警，不删除记录。
- 金额以整数分存储；票号为文本。保留原始文件名、内容哈希、相对路径与变更事件。时间保存带时区的时间戳，界面按 Asia/Shanghai 展示。
- 优先复核五类故障：大文件未复制完、输出 PDF 被监控误收、多页漏排、生成期间退出、重复点击确认。不得因重试重复入账或提前报销。

## 文件与职责

应用目录 src/invoice_manager/：config.py 与 db.py 管配置和事务；ingest.py、watcher.py、fields.py 管校验和登记；layout.py 管纯排版；batches.py 管批次与状态；api.py、export.py 和 static/ 管本地交互。skills/invoice-manager/SKILL.md 与 scripts/start.ps1 提供统一启动入口。测试按下列任务放入 tests/。每项先写失败测试、实现最小功能、运行对应测试、通过后单独提交。

## Task 1: 初始化本地台账

- [ ] 在 tests/test_ledger.py 定义首次预览不写入、确认后二次初始化不重建、中文目录与盘符缺失的测试。创建 pyproject.toml 与测试依赖，运行 python -m pytest tests/test_ledger.py -q，先确认测试确因缺失行为失败。
- [ ] 实现 preview_root(path) 和 initialize_root(path, selection)。配置仅保存已选择目录；缺失时创建原件、报销批次和数据子目录。SQLite 定义 invoices、batches、batch_items、events，约束哈希唯一、外键和合法状态。恢复时发现数据库损坏不得静默重建。
- [ ] 重跑测试；比较初始化前后既有文件哈希不变，迁移版本及中文路径持久化。提交本步。

## Task 2: 上传、目录发现与核对

- [ ] tests/test_ingest.py 构造同内容异名、慢速复制、同票号不同内容、样例 PDF 和生成目录，验证上传事件与监控事件竞争时仅一条记录，重启补扫可恢复。
- [ ] 两入口共享 ingest(path, source)。支持 PDF/JPEG/PNG，建议单文件 20 MiB；流式限额、检查签名并试读。上传副本使用唯一 ID 命名、不覆盖；外部投放保留原位。监控等文件稳定后登记；排除样例、数据、临时与报销批次目录。记录变化通知前端刷新；提供重扫和监控健康状态。
- [ ] 从文本 PDF 提取候选票号、日期、销售方及价税合计，无法确定则留空。核对必要字段后才由待核对变为可报销；仅疑似同票号时提示，不删除。用 python -m pytest tests/test_ingest.py -q 验证并提交。

## Task 3: 横向四合一模板

- [ ] tests/test_layout.py 生成带方向箭头、四角标记和唯一编号的合成票，覆盖 1、4、5 张、EXIF 方向、PDF 页旋转和多页源。先确认失败。
- [ ] 实现 render_batch(items, target)：目标 297 × 210 mm，对照样例整页顺时针旋转 90° 后的视觉效果配置边距和格间距；打开即横向且文字正读，不依赖打印机旋转。按预览顺序从左至右、从上至下放入四格，等比例居中；PDF 尽量保留矢量，不重绘二维码。末页空格不补票。
- [ ] 多页源预览页数和顺序，由用户明确选择整份顺序排入（每源页一格，金额按发票只计一次）或退出本批次；禁止默认仅取第一页。损坏或无法解密时停止并指出问题文件。
- [ ] python -m pytest tests/test_layout.py -q；渲染合成结果，和本地样例横置效果并排验收文字朝向、二维码和四角完整性。不把真实发票图像带入 Git。提交本步。

## Task 4: 批次与报销确认

- [ ] tests/test_batches.py 验证 5 张单页票生成 2 页、重复选择不重复计费、输出失败或磁盘断开时不改变发票状态。
- [ ] 实现 generate(invoice_ids, page_choices, request_id)：校验状态和已核对金额，记录有序批次，临时写入并验证 PDF 后发布至唯一路径；事务写入关联并改为待报销。使用生成中批次及启动对账处理文件发布与数据库提交之间的中断。
- [ ] 单独实现 confirm(batch_id)，记录时间、批次及事件；幂等处理重复点击。已报销不能再次入批，重新打开已生成文件不改状态。运行 python -m pytest tests/test_batches.py -q 后提交。

## Task 5: 本机界面与台账导出

- [ ] tests/test_api.py 和 tests/test_ui.py 覆盖初始化预览/确认、文件上传、新票刷新、预览与核对、多选、生成、下载及单独确认，并验证跨来源写入被拒绝。
- [ ] 构建同源接口 /api/setup、/api/invoices、/api/uploads、/api/scan、/api/batches、/api/batches/{id}/pdf、/api/batches/{id}/confirm、/api/export；原件按 ID 读取。首页显示监控状态与各状态数量，列表支持搜索/筛选/排序、预览、编辑留痕和批次总额；短轮询更新外部投放记录，不丢失已有勾选。
- [ ] 导出 CSV/XLSX，票号保留前导零，防止文本被当作公式。打开生成 PDF 供用户自行打印，不调用打印机。用 python -m pytest tests/test_api.py tests/test_ui.py -q 加浏览器实操验证后提交。

## Task 6: Skill、启动与 Windows 交付

- [ ] tests/test_launcher.py 验证仅监听回环、重复启动复用同一实例、已有指定目录不回退默认盘。Skill 提供启动、目录检查、重扫和打开管理页入口；报销确认仍由用户操作。
- [ ] 增加 scripts/start.ps1、SKILL.md、README 的安装/启动/停止和备份恢复说明。恢复演练同时覆盖原件、批次输出和一致的 SQLite 备份。所有验收使用单独的测试管理目录。
- [ ] 在 Windows 运行 python -m pytest -q；用浏览器分别上传、直接复制和停机投放，核实线上发现与重启补扫；生成后关闭重开，验证状态仍为待报销，确认后才为已报销。记录命令、结果及版式对照结论，提交并交付审阅。

**执行顺序：** 1 → 2；3 可使用合成数据独立验证；4 依赖 1–3；5、6 完成端到端验收。验收失败保留测试数据并修复，不使用真实台账做自动化回归。暂不实现自动打印、云同步或云 OCR。
