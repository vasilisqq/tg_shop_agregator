import { bindProductBack, restoreCatalogDocument } from "./catalog-history.mjs";

restoreCatalogDocument();
bindProductBack(document.querySelector(".product-back"));
if (document.querySelector("#product-gallery")) {
  const startup = document.getElementById("product-startup");
  import("./product-gallery.mjs").then(({ startProduct }) => startProduct(document, startup)).catch(() => {
    startup.hidden = true;
  });
}
