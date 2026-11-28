FROM python:3.15-slim
WORKDIR /app
COPY server.py .
ENV PORT=7865 OUTPUT_DIR=/music/generated/ace-step ACE_STEP_MOCK=1
EXPOSE 7865
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','7865')+'/health',timeout=3).status==200 else 1)"
CMD ["python", "-u", "server.py"]
