# 影片合併（Video Merger）

拖拉多支影片進視窗、排好順序、一鍵合併輸出成一支的桌面小工具（Windows）。

> 誠實聲明：本工具由人類提出需求與規格、驗收成品，AI（大型語言模型 Agent）負責程式施工。設計判斷與品管由人類把關。全部文件與介面為繁體中文。

## 功能
- **拖拉加入**：把影片檔直接拖進視窗（支援含中文/特殊字元的長路徑——內部以 Win32 寬字元 API 處理拖放，避開常見的 ANSI 解碼炸裂）
- **排序三模式**：手動上下移 / 檔名自然排序（數字照大小排）/ 影片長度排序
- **雙引擎**：直接流複製（無損、極快，適合同規格檔）與重編碼（規格不一致時自動轉檔對齊）
- **SAR 修正**：合併不同顯示比例來源時自動處理，避免輸出被拉伸變形
- 進度顯示、完成後自動開輸出資料夾

## 環境需求
- Windows 10/11
- [ffmpeg](https://ffmpeg.org/download.html)（含 ffprobe）：下載後放進本資料夾的 `tools/` 子目錄（`tools/ffmpeg.exe`、`tools/ffprobe.exe`）
  - 本工具以外部命令方式呼叫 ffmpeg，不隨附二進位檔。ffmpeg 部分組建採 GPL 授權，請依您下載來源的授權條款使用。

## 執行（原始碼）
```bash
pip install windnd   # 可選備援：主要拖放由內建 Win32 寬字元掛鉤處理，掛鉤失敗時才退回 windnd
python video_joiner.py
```

## 打包成 EXE（選配）
```bash
pip install pyinstaller
pyinstaller 影片合併工具.spec
```

## 資料夾結構
```
video_joiner.py        主程式
影片合併工具.spec      PyInstaller 打包設定
tools/                 （自行建立）放 ffmpeg.exe 與 ffprobe.exe
```

## 授權
見倉庫根目錄 LICENSE。
