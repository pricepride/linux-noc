# 00 리눅스 서버 통합 관제 콘솔 (Linux NOC)

별도 패키지 설치 없이 Python 3 기본 라이브러리만으로 동작하는 실시간 리눅스 서버 관제 웹 서버입니다.

## 빠른 실행 (리눅스 서버에서 실행)

```bash
python3 server.py --host 0.0.0.0 --port 8080
```

실행 후 **PC 웹 브라우저**에서 아래 주소로 접속하세요:

```
http://<리눅스서버_IP>:8080
```

> 리눅스 서버 IP 확인: `hostname -I`

## 백그라운드 상시 실행 (systemd 등록)

```bash
chmod +x install.sh
./install.sh 8080
```

## 옵션

- `--port 8080` : 웹 포트 변경
- `--allow-control` : 웹에서 `systemctl restart` 등 서비스 제어 허용 (기본은 읽기 전용 안전 모드)
- `--token <비밀토큰>` : 접속 시 `?token=<비밀토큰>` 인증 요구
