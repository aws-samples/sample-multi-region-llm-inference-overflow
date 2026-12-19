# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Generate docs/overview.drawio, the one-page architecture at the top of the README.

Run from the repository root: python3 docs/make_overview.py, then render it with
node docs/render-drawio.js docs/overview.drawio docs overview and rename the PNG to docs/overview.png.
"""
import html
from pathlib import Path

cells = []
_id = [1]


def nid():
    _id[0] += 1
    return f"c{_id[0]}"


def esc(s):
    return html.escape(s, quote=True)


def box(x, y, w, h, label, style):
    i = nid()
    cells.append(f'<mxCell id="{i}" value="{esc(label)}" style="{style}" vertex="1" parent="1">'
                 f'<mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/></mxCell>')
    return i


def icon(x, y, res, color, label, size=56):
    style = ("sketch=0;outlineConnect=0;fontColor=#232F3E;gradientColor=none;strokeColor=#ffffff;dashed=0;"
             "verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;fontSize=13;fontStyle=0;"
             f"aspect=fixed;shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.{res};fillColor={color};")
    return box(x, y, size, size, label, style)


def text(x, y, w, h, label, size=13, bold=False, color="#232F3E", align="center"):
    style = (f"text;html=1;strokeColor=none;fillColor=none;align={align};verticalAlign=middle;whiteSpace=wrap;"
             f"fontSize={size};fontColor={color};" + ("fontStyle=1;" if bold else ""))
    return box(x, y, w, h, label, style)


def edge(src, dst, color="#232F3E", dashed=False, pts=None, exit=None, entry=None, width=2):
    i = nid()
    style = (f"edgeStyle=orthogonalEdgeStyle;rounded=1;html=1;endArrow=block;endFill=1;strokeWidth={width};"
             f"strokeColor={color};" + ("dashed=1;" if dashed else ""))
    if exit:
        style += f"exitX={exit[0]};exitY={exit[1]};exitDx=0;exitDy=0;"
    if entry:
        style += f"entryX={entry[0]};entryY={entry[1]};entryDx=0;entryDy=0;"
    geo = '<mxGeometry relative="1" as="geometry">'
    if pts:
        geo += '<Array as="points">' + "".join(f'<mxPoint x="{a}" y="{b}"/>' for a, b in pts) + '</Array>'
    geo += '</mxGeometry>'
    cells.append(f'<mxCell id="{i}" style="{style}" edge="1" parent="1" source="{src}" target="{dst}">{geo}</mxCell>')


def step(x, y, n):
    style = ("ellipse;html=1;fillColor=#232F3E;strokeColor=none;fontColor=#FFFFFF;fontStyle=1;fontSize=13;"
             "align=center;verticalAlign=middle;")
    return box(x, y, 26, 26, str(n), style)


GROUP = ("rounded=1;arcSize=4;html=1;whiteSpace=wrap;verticalAlign=top;align=left;spacingLeft=12;spacingTop=8;"
         "fontSize=15;fontStyle=1;")

# --- Your application (customer-owned) ---
app = box(20, 150, 250, 250, "Your application<br><span style=\"font-weight:normal;font-size:12px\">your code and compute,<br>"
          "not part of this sample</span>",
          GROUP + "fillColor=#F5F5F5;strokeColor=#7F7F7F;dashed=1;fontColor=#232F3E;")
router = box(40, 225, 210, 115, "<b>Router library</b><br>runs in your process<br>(Python, TypeScript, Java)<br>"
             "<span style=\"font-size:11px\">replaces invoke_endpoint</span>",
             "rounded=1;html=1;whiteSpace=wrap;fillColor=#FFFFFF;strokeColor=#232F3E;fontSize=13;")

# --- Control plane (this sample) ---
ctl = box(330, 20, 540, 175, "This sample: controller", GROUP + "fillColor=#FFF8F0;strokeColor=#ED7100;fontColor=#232F3E;")
ddb = icon(380, 70, "dynamodb", "#C925D1", "Amazon DynamoDB<br>global table: weights")
lam = icon(572, 70, "lambda", "#ED7100", "AWS Lambda<br>controller")
eb = icon(764, 70, "eventbridge", "#E7157B", "Amazon EventBridge<br>every minute")
edge(eb, lam, exit=(0, 0.5), entry=(1, 0.5))
edge(lam, ddb, exit=(0, 0.5), entry=(1, 0.5))

# --- Regions ---
REGION = GROUP + "fillColor=#FFFFFF;strokeColor=#00A4A6;fontColor=#00A4A6;"
home = box(330, 255, 250, 225, "Home Region", REGION)
over = box(620, 255, 250, 225, "Overflow Region<br><span style=\"font-weight:normal;font-size:12px\">same geography</span>", REGION)
for gx, sub in ((330, "serves your traffic"), (620, "standby: cold (0 copies)<br>or created on demand")):
    icon(gx + 40, 322, "sagemaker", "#01A88D", "", 52)
    icon(gx + 158, 322, "eks", "#ED7100", "", 52)
    text(gx + 10, 380, 230, 40, "SageMaker AI endpoint,<br>HyperPod or Amazon EKS", 12)
    text(gx + 10, 425, 230, 40, sub, 12, color="#545B64")

# --- Edges ---
edge(ctl, home, color="#ED7100", dashed=True, exit=(0.231, 1), entry=(0.5, 0))
edge(ctl, over, color="#ED7100", dashed=True, exit=(0.769, 1), entry=(0.5, 0))
text(462, 210, 120, 20, "watches capacity", 12, color="#ED7100", align="left")
text(752, 210, 120, 34, "starts, grows,<br>releases", 12, color="#ED7100", align="left")
edge(ddb, router, color="#C925D1", dashed=True, exit=(0, 0.5), entry=(0.9, 0), pts=[(229, 98)])
text(236, 72, 120, 20, "reads weights", 12, color="#C925D1", align="left")
edge(router, home, color="#232F3E", exit=(1, 0.7), entry=(0, 0.169), width=3)
edge(router, over, color="#232F3E", exit=(0.5, 1), entry=(0.5, 1), pts=[(145, 515), (745, 515)], width=3)
text(254, 268, 74, 20, "e.g. 80%", 12, bold=True)
text(330, 517, 260, 20, "e.g. 20% during overflow", 12, bold=True)

# --- numbered steps ---
steps = [
    "Home cannot add capacity: stalled scale-out, insufficient capacity, quota, saturation or errors.",
    "The controller pre-warms or creates a standby in another Region and keeps the first one that serves.",
    "It writes routing weights to the DynamoDB global table.",
    "The router in your application sends each request by weight, and retries overloaded requests elsewhere.",
    "When home recovers, traffic drains back and the standby is released.",
]
for k, s in enumerate(steps):
    y = 565 + k * 30
    step(20, y, k + 1)
    text(56, y - 2, 820, 30, s, 13, align="left")
# step badges on the picture
step(548, 52, 1)
step(706, 222, 2)
step(356, 52, 3)
step(256, 212, 4)

xml = ('<mxfile host="drawio"><diagram id="overview" name="Overview"><mxGraphModel dx="1000" dy="700" grid="0" '
       'gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="0" pageScale="1" '
       'pageWidth="900" pageHeight="740" math="0" shadow="0"><root><mxCell id="0"/><mxCell id="1" parent="0"/>'
       + "".join(cells) + "</root></mxGraphModel></diagram></mxfile>\n")
Path("docs/overview.drawio").write_text(xml, encoding="utf-8")
print("cells:", len(cells))
