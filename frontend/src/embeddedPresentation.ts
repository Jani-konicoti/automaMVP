export const embeddedPresentationPath = window.location.pathname.replace(/\/$/, "");
export const isPaghePresentation = embeddedPresentationPath === "/presentazione-paghe";
export const isEmbeddedPresentation = isPaghePresentation || embeddedPresentationPath === "/presentazione-cpeople";
export const pagheUsername = isPaghePresentation
  ? new URLSearchParams(window.location.search).get("username")?.trim()
  : undefined;
