# 考研英语单词背诵网站 MVP（绿芽词记）

这是由 Taskflow 工作流试运行生成的可运行 Web 应用，包含 Python 标准库后端与中文静态前端。围绕「词书导入 → 今日新词与间隔复习 → 拼写测试 → 错词本 → 进度统计」组织学习闭环，支持 CSV / JSON 导入词书与备份导出，数据保存在本地进程内存中。

## 界面预览

**应用首页**：展示「每天一点点，考研词汇稳稳拿下」主题、词书数量 / 单词总数 / 已学单词 / 拼写正确率概览，以及词书管理、今日学习、拼写测试三个入口。

![绿芽词记首页](screenshots/landing.png)

**词书管理**：创建词书，按 JSON 或 CSV 表头（`word,meaning,phonetic,example`）导入单词，查看、编辑或删除词书与词条。

![词书管理与导入](screenshots/books.png)

**今日学习**：按间隔重复展示今日新词与待复习词，逐词标记「认识 / 不认识」并即时更新复习状态。

![今日学习](screenshots/today.png)

**拼写测试**：根据中文释义输入英文拼写，系统即时判定并更新错词本与复习队列。

![拼写测试](screenshots/spelling.png)

## 文件

- `app.py`：标准库 HTTP 服务，负责页面托管、业务接口与内存状态。
- `index.html`：独立前端页面，通过 `fetch()` 调用后端接口。
- `README.md`：本说明。

## 启动

```bash
cd <当前目录>
python app.py
```

启动后终端会打印实际监听地址，例如 `P6 实际监听地址: http://127.0.0.1:3137/`。
默认端口是 3137，若已被占用会自动顺延到下一个可用端口，不需要手动改端口。

## 已生成接口

- `/api/config`
- `/api/books`
- `/api/plan/today`
- `/api/plan`
- `/api/wrong`
- `/api/stats`
- `/api/settings`
- `/api/retest`
- `/api/events`
- `/api/export`
- `/api/upload`
- `/api/study/answer`
- `/api/spelling/test`
- `/api/plan/preview`
- `/api/import/backup`
- `/api/data`

## 说明

- 不需要安装第三方依赖。
- 业务数据保存在进程内存中，重启服务后会清空。
- 运行后会在同目录生成 `runtime.json`，记录实际端口、地址与进程号。
- 也可以直接双击 `index.html` 预览，页面会自动请求 http://127.0.0.1:3137/ ，
  但需要后端已按上面的命令启动。
