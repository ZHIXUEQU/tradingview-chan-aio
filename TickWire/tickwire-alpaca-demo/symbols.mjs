export const SYMBOLS = (process.env.SYMBOLS || 'AAPL,TSLA,NVDA,COIN,PLTR,HOOD,OKLO,SOXL,AMD,MU,AVGO,ORCL,MRNA,QQQ,SPY,YINN,YANG')
  .split(',').map((s) => s.trim()).filter(Boolean);

export function requireKeys() {
  if (!process.env.APCA_API_KEY_ID || !process.env.APCA_API_SECRET_KEY) {
    console.error('Missing APCA_API_KEY_ID / APCA_API_SECRET_KEY environment variables.');
    process.exit(2);
  }
}
