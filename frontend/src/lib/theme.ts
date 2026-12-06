export type Theme = "dark" | "light";

const KEY = "ri.theme";

export function currentTheme(): Theme {
  return document.documentElement.classList.contains("dark") ? "dark" : "light";
}

export function setTheme(theme: Theme): void {
  document.documentElement.classList.toggle("dark", theme === "dark");
  try {
    localStorage.setItem(KEY, theme);
  } catch {
    /* storage unavailable */
  }
}

const INSPECTOR_KEY = "ri.inspector";

/** Whether the technical inspector is offered on run pages (hidden by default for ordinary users). */
export function inspectorEnabled(): boolean {
  try {
    return localStorage.getItem(INSPECTOR_KEY) === "1";
  } catch {
    return false;
  }
}

export function setInspectorEnabled(on: boolean): void {
  try {
    localStorage.setItem(INSPECTOR_KEY, on ? "1" : "0");
  } catch {
    /* storage unavailable */
  }
}
