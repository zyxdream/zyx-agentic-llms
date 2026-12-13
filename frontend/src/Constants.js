import config from './localConfig.generated.json';
export const API_URL = config.apiUrl;
export const BASE_PATH = config.basePath || '/';
export default config;
