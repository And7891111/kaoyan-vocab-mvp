# 考研英语单词背诵网站 MVP

这是由工作流试运行生成的最小 Web 应用，包含真实可运行的 Python 后端与中文静态前端。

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
