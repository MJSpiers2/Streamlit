# Use a lightweight official Python image
FROM python:3.11-windowsservercore-1809

WORKDIR /app

RUN python -m pip install --no-cache-dir --upgrade pip

# python-crfsuite (used by usaddress) needs the MSVC C++ runtime (msvcp140.dll), which servercore lacks
RUN powershell -Command \
    "Invoke-WebRequest -Uri https://aka.ms/vs/17/release/vc_redist.x64.exe -OutFile C:\vc_redist.x64.exe; \
     Start-Process C:\vc_redist.x64.exe -ArgumentList '/install','/quiet','/norestart' -Wait; \
     Remove-Item C:\vc_redist.x64.exe"

COPY requirements.txt .
RUN pip install --no-cache-dir \
    --trusted-host pypi.org \
    --trusted-host files.pythonhosted.org \
    -r requirements.txt

COPY .streamlit/ ./.streamlit/
COPY *.crt ./
COPY *.key ./
COPY . .

EXPOSE 8504

HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8504/_stcore/health')" || exit 1

CMD ["streamlit", "run", "streamlit_app.py", "--server.port=8504", "--server.address=0.0.0.0", "--server.headless=true"]
