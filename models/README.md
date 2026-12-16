# Pose Landmarker 모델 파일 안내

GitHub 저장소 용량 관리를 위해 바이너리 모델 파일(`pose_landmarker_lite.task`, 약 5.5 MB)은 `.gitignore`로 제외했습니다.

실행 전 아래 명령으로 공식 Google AI Edge 모델을 내려받아 이 폴더(`models/`)에 저장하세요.

### Windows (PowerShell)
```powershell
curl.exe -fSL https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task -o models\pose_landmarker_lite.task
```

### Raspberry Pi 5 / Linux (bash)
```bash
curl -fSL https://storage.googleapis.com/mediapipe-models/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task -o models/pose_landmarker_lite.task
```
