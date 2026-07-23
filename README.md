# Auto Report MVP

SQLite, FastAPI, pandas, Jinja2로 구성한 내부용 자동 보고서 서버입니다.

## 실행

```powershell
cd outputs
python -m pip install -r requirements.txt
$env:GETDATA_MOCK_DELAY="2"
python -m uvicorn backend.app.main:app --reload --port 8001
```

브라우저에서 `http://127.0.0.1:8001`을 엽니다. 실제 운영 동작과 같은 지연을 확인하려면 `GETDATA_MOCK_DELAY`를 설정하지 마세요(20~30초).

## 실제 사내 연동 지점

- `backend/app/main.py`의 `mock_get_data()` 본문을 사내 `GetData(conditions)` 호출로 교체합니다.
- `mock_send_email()`의 DB 로그 부분을 사내 메일 POST 호출로 교체합니다.
- SQLite DB와 생성 파일은 각각 `storage/auto_report.db`, `storage/xlsx`, `storage/html`에 저장됩니다.

가공 코드는 `transform(df, conditions) -> pandas.DataFrame` 함수를 포함해야 합니다. 등록 코드는 서버 권한으로 실행되므로 이 MVP는 신뢰할 수 있는 내부 관리자만 코드 등록 화면에 접근한다는 전제입니다. 운영 전에는 사내 인증/권한, 별도 작업 큐, 격리된 실행 워커를 추가하세요.

HTML 템플릿에서는 `conditions`, `columns`, `rows`, `row_count`, `generated_at`을 사용할 수 있습니다. 생성된 HTML은 5MB 미만일 때만 저장됩니다.
