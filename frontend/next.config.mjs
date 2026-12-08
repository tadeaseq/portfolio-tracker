/** @type {import('next').NextConfig} */
const nextConfig = {
  // `next build` also writes a self-contained server (.next/standalone) that the
  // Docker image runs without node_modules. `next dev` is not affected.
  output: "standalone",
};

export default nextConfig;
