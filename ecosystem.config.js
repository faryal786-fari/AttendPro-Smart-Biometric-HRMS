// AttendPro — PM2 process manager config
// Manages: FastAPI backend (port 8000) + uFace800 ADMS server (port 8080)
//
// Start all:  pm2 start C:\AttendPro\ecosystem.config.js
// Save:       pm2 save
// Auto-boot:  pm2 startup  (run the command it prints as Admin)

module.exports = {
  apps: [
    {
      name: 'attendpro-backend',
      script: 'python',
      args: '-m uvicorn backend.main:app --host 0.0.0.0 --port 8000',
      cwd: 'C:/AttendPro',
      interpreter: 'none',
      env: {
        PYTHONPATH: 'C:/AttendPro',
        ATTENDANCE_DATA_DIR: 'C:/AttendPro/data',
        APP_TIMEZONE: 'Asia/Karachi',
        ATTENDPRO_PUBLIC_ORIGIN: 'http://192.168.10.19:8000',
        ATTENDPRO_ALLOWED_ORIGINS: 'http://192.168.10.19:8000,http://localhost:8000,http://127.0.0.1:8000',
        // Supabase credentials and SECRET_KEY are loaded from C:\AttendPro\.env at startup
      },
      watch: false,
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      log_file: 'C:/AttendPro/data/logs/backend.log',
      error_file: 'C:/AttendPro/data/logs/backend-error.log',
      out_file: 'C:/AttendPro/data/logs/backend-out.log',
      time: true,
    },
    {
      name: 'uface800-adms',
      script: 'C:/Users/MoAzZaM/uface800-adms/uface800-adms/src/server.js',
      cwd: 'C:/Users/MoAzZaM/uface800-adms/uface800-adms',
      watch: false,
      autorestart: true,
      max_restarts: 10,
      restart_delay: 3000,
      env: {
        ATTENDPRO_BACKEND_URL: 'http://127.0.0.1:8000',
        TIMEZONE: '5',
      },
      log_file: 'C:/Users/MoAzZaM/uface800-adms/uface800-adms/logs/adms.log',
      error_file: 'C:/Users/MoAzZaM/uface800-adms/uface800-adms/logs/adms-error.log',
      out_file: 'C:/Users/MoAzZaM/uface800-adms/uface800-adms/logs/adms-out.log',
      time: true,
    },
  ],
};
