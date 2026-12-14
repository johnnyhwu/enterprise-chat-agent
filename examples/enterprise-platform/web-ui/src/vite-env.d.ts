/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_ENABLE_DEV_IDENTITIES?: string;
  readonly VITE_MODEL_LABEL?: string;
}
interface ImportMeta {
  readonly env: ImportMetaEnv;
}
