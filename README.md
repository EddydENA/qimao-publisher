# qimao-publisher（七猫小说批量上传工具）

面向七猫原创作家专区（`https://zuozhe.qimao.com`）的批量发文与排期管理工具（支持 CLI 命令行与 Tkinter 桌面图形界面）。

参考并基于开源项目 [rockbenben/fanqie-publisher](https://github.com/rockbenben/fanqie-publisher)（MIT License）的文件解析、排期算法与防错位安全架构重构，针对七猫作家后台的编辑器 DOM 结构、分卷与发布规则做了深度适配，已在真实七猫作家后台完成跨多卷连续发布验证。

## 核心特性

1. **原生分段渲染**：按段落构造七猫编辑器原生 `<p class="js-range-dom">` 节点并校验段落数，修复直接写入 `innerText` 导致整章粘连成一整段的问题。
2. **严格分卷识别与安全锁**：支持中文/阿拉伯数字分卷序号提取、`--auto-volume` 跨卷自动新建与切换（含零章新书默认「正文」首卷自动重命名），并内置严格分卷防错卷校验。
3. **弹窗自动化处理**：首次发布自动识别并确认「重要提醒 / 我已阅读并知晓」弹窗，支持无头模式（`--headless`）稳定批跑。
4. **字数、标题与排期防错**：
   - 自动拦截正文 `< 1,000` 字或 `> 50,000` 字、标题/卷名 `> 20` 字的章节，并对 `< 2,000` 字给出提醒；
   - 定时发布前自动核对线上已有最晚排期，防止倒序排期；支持 `--auto-continue` 从队尾次日自动顺延。
5. **绝不跳章与双道对账**：七猫发布后不支持删除章节或调整所属分卷，因此在 `publish` / `schedule` / `publish-drafts` 模式下，单章重试失败后立即中止整批并输出压缩重跑范围；整批结束后自动拉取平台真实章节列表完成发后对账，失败自动留存截图至 `errors/` 目录。

## 快速开始

### 1. 环境准备

需要 Python 3.10+ 与 Playwright：

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. 初始化配置（可选）

复制配置模板并根据需要修改默认参数（也可以直接在图形界面中填写并自动保存）：

```bash
cp config.example.json config.json
```

> `config.json` 与 `.qimao_auth_state.json` 均已加入 `.gitignore`，不会被提交到 Git。

### 3. 登录或导入 Cookie

```bash
# 方式 A：打开浏览器手动登录七猫作家后台并保存登录态
python qimao_upload.py login

# 方式 B：导入浏览器导出的 Cookie（支持 Netscape cookies.txt / Cookie-Editor JSON / Header）
python qimao_upload.py import-cookie ./cookies.txt
```

### 4. 图形界面启动

Windows 可直接双击 `run.bat`，或在终端运行：

```bash
python qimao_gui.py
```

## 命令行常用用法

```bash
# 1. 查看账号下作品列表（获取 YOUR_BOOK_ID）
python qimao_upload.py books

# 2. 作品体检（检查分卷、章号缺口、审核驳回、排期倒序与建议续排日）
python qimao_upload.py audit --book-id YOUR_BOOK_ID

# 3. 查看平台当前已发布/定时章节与草稿箱数量
python qimao_upload.py chapters --book-id YOUR_BOOK_ID

# 4. 预演检查（核对标题<=20字、正文1000-50000字、分卷与排期，不实际上传）
python qimao_upload.py upload "./chapters" --book-id YOUR_BOOK_ID --chapters 1-5 --draft --dry-run

# 5. 先存草稿箱核对排版与段落
python qimao_upload.py upload "./chapters" --book-id YOUR_BOOK_ID --chapters 1-3 --draft --auto-volume

# 6. 草稿箱按章号升序一键转定时发布（加 --publish 可立即发布）
python qimao_upload.py publish-drafts --book-id YOUR_BOOK_ID --schedule 2026-12-25 --per-day 4 --time 08:00,12:00,18:00,21:00

# 7. 直接批量定时发布（--auto-continue 自动顺延现有定时队列的下一个日期）
python qimao_upload.py upload "./chapters" --book-id YOUR_BOOK_ID --chapters 1-20 --auto-continue --per-day 4 --time 08:00,12:00,18:00,21:00 --auto-volume
```

## 目录与章节格式

支持平铺目录或按分卷建子目录，文件支持 `.md` / `.txt`（UTF-8 / GBK 自动兼容）：

```text
chapters/
├── 01_卷一_起势/
│   ├── 001_开篇.txt
│   └── 002_入局.txt
└── 02_卷二_破局/
    └── 003_风起.txt
```

## 致谢与许可

- 本项目的文件解析、自然排序、排期计算与安全闸设计参考并改编自 [rockbenben/fanqie-publisher](https://github.com/rockbenben/fanqie-publisher)，特此致谢。
- 本项目基于 [MIT License](LICENSE) 开源。
