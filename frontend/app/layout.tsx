// Fonts come from npm packages (fontsource) and are served by the app itself: the build
// needs no connection to Google Fonts (a failed download there used to mean silently
// missing fonts or a failed deploy) and the browser asks no third party for them.
// latin-ext is included, so Czech letters (č, ř, ů...) use the same font.
import "@fontsource-variable/inter/wght.css";
import "@fontsource-variable/source-serif-4/wght.css";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "@fontsource/ibm-plex-mono/600.css";
import "./globals.css";

export const metadata = {
  title: "Portfolio Tracker",
  description: "Your portfolio across brokers, in one place.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="bg-paper text-ink min-h-screen font-sans">{children}</body>
    </html>
  );
}
