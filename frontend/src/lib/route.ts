import { useEffect, useState } from "react";

// Routes live in the URL hash, so any view can be bookmarked or reloaded behind nginx without server routing.
export type Route =
  | { page: "home" }
  | { page: "run"; id: string; tab?: string }
  | { page: "approvals" }
  | { page: "reports" }
  | { page: "settings" };

export function parseRoute(hash: string): Route {
  const run = /^#\/runs\/([0-9a-f]{32})(?:\/([a-z]+))?$/.exec(hash);
  if (run) return { page: "run", id: run[1]!, tab: run[2] };
  if (hash === "#/approvals") return { page: "approvals" };
  if (hash === "#/reports") return { page: "reports" };
  if (hash === "#/settings") return { page: "settings" };
  return { page: "home" };
}

export function href(route: Route): string {
  switch (route.page) {
    case "run":
      return `#/runs/${route.id}${route.tab ? `/${route.tab}` : ""}`;
    case "home":
      return "#/";
    default:
      return `#/${route.page}`;
  }
}

export function navigate(route: Route): void {
  window.location.hash = href(route);
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const onHash = () => setRoute(parseRoute(window.location.hash));
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  return route;
}
