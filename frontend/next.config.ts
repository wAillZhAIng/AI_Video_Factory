import type { NextConfig } from "next";

const backend = new URL(process.env.FACTORY_API_ORIGIN || "http://127.0.0.1:8000");
if (!['127.0.0.1', 'localhost', 'backend'].includes(backend.hostname) || backend.protocol !== 'http:'
  || backend.username || backend.password || backend.pathname !== '/' || backend.search || backend.hash) {
  throw new Error("FACTORY_API_ORIGIN must be a loopback or Compose backend HTTP origin; never expose an arbitrary proxy target");
}

const nextConfig: NextConfig = {
  output: process.env.FACTORY_STANDALONE === "true" ? "standalone" : undefined,
  distDir: process.env.NEXT_BUILD_DIR || ".next",
  poweredByHeader: false,
  devIndicators: false,
  experimental: { proxyTimeout: 120000 },
  async rewrites() {
    return [{ source: "/factory-api/:path*", destination: `${backend.origin}/:path*` }];
  },
};

export default nextConfig;
