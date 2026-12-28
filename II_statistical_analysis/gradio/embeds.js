// Draws the charts from prerender_embeds.py directly in a page:
//   const charts = await window.bundestagCharts.load();
//   charts.show(element, "total");
(() => {
    const base = document.currentScript.src;

    const mobileLayoutFor = (requestedView, compactPair) => {
/* MOBILE_CHART_LAYOUT_JS */
        return mobileChartLayout;
    };

    const loadScript = (url) => new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = url;
        script.onload = resolve;
        script.onerror = () => reject(new Error(`Could not load ${url}`));
        document.head.append(script);
    });

    // The blog's Content Security Policy blocks the blob: image in Plotly's own PNG download.
    const downloadPng = async (chart, name) => {
        const scale = 2;
        const {width, height} = chart.getBoundingClientRect();
        const image = new Image();
        image.src = await window.Plotly.toImage(chart, {format: "svg", width, height});
        await image.decode();
        const canvas = document.createElement("canvas");
        canvas.width = width * scale;
        canvas.height = height * scale;
        canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
        const link = document.createElement("a");
        link.href = canvas.toDataURL("image/png");
        link.download = `zwischenrufe-${name}.png`;
        link.click();
    };

    const touchScreen = window.matchMedia("(any-pointer: coarse)");

    const show = (element, name, {figure, view, compact}) => {
        const mobileChartLayout = mobileLayoutFor(view, compact);
        const chart = document.createElement("div");
        element.replaceChildren(chart);
        let visible = false;
        let drawnWidth;
        let drawnMobile;

        const draw = () => {
            const width = Math.round(element.clientWidth);
            // Same limits as in the Space, where the frame includes a 1px border per side.
            const mobile = width <= 598 && (!compact || touchScreen.matches);
            if (!width || (width === drawnWidth && mobile === drawnMobile)) return;

            const layout = structuredClone(figure.layout);
            Object.assign(layout, {width, autosize: false});
            if (mobile) {
                for (const [key, value] of Object.entries(mobileChartLayout(figure, width, figure.layout))) {
                    const path = key.split(".");
                    const property = path.pop();
                    const target = path.reduce((object, part) => object[part] ??= {}, layout);
                    target[property] = value;
                }
            }
            // Reserve the space at once, but draw only when the reader gets close.
            element.style.height = `${layout.height}px`;
            if (!visible) return;

            if (mobile !== drawnMobile) window.Plotly.purge(chart);
            drawnWidth = width;
            drawnMobile = mobile;
            window.Plotly.react(chart, figure.data, layout, {
                displaylogo: false,
                displayModeBar: mobile ? false : "hover",
                modeBarButtons: [[{
                    name: "download",
                    title: "Als PNG herunterladen",
                    icon: window.Plotly.Icons.camera,
                    click: (graph) => downloadPng(graph, name),
                }]],
            });
            // Let the page scroll when a finger starts on a chart.
            chart.querySelectorAll(".main-svg, .draglayer, .drag").forEach((layer) => {
                layer.style.touchAction = mobile ? "manipulation" : "";
            });
        };

        new ResizeObserver(draw).observe(element);
        const observer = new IntersectionObserver((entries) => {
            if (!entries.some((entry) => entry.isIntersecting)) return;
            observer.disconnect();
            visible = true;
            draw();
        }, {rootMargin: "1000px 0px"});
        draw();
        observer.observe(element);
    };

    window.bundestagCharts = {
        load: async () => {
            const response = await fetch(new URL("plots.json", base));
            if (!response.ok) throw new Error(`Could not load the charts: ${response.status}`);
            const {plotly, plots} = await response.json();
            await loadScript(new URL(plotly, base));
            return {
                has: (name) => Object.hasOwn(plots, name),
                show: (element, name) => show(element, name, plots[name]),
            };
        },
    };
})();
