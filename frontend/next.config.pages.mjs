/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "export",
  basePath: "/twiggy-genie",
  assetPrefix: "/twiggy-genie/",
  trailingSlash: true,
  images: {
    unoptimized: true,
  },
};

export default nextConfig;
