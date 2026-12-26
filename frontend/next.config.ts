import type { NextConfig } from "next";

import { buildSecurityHeaders } from "./src/lib/bffSecurity";

const nextConfig: NextConfig = {
  output: "standalone",
  async headers() {
    return [
      {
        source: "/(.*)",
        headers: buildSecurityHeaders(),
      },
    ];
  },
};

export default nextConfig;
