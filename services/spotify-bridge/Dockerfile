FROM python:3.12-slim
WORKDIR /app
COPY server.py .
ENV PORT=8082
EXPOSE 8082
USER nobody
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8082')+'/health',timeout=3).status==200 else 1)"
CMD ["python", "-u", "server.py"]
