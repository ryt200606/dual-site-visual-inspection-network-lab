"""Two-level fully convolutional U-Net with skip connections for grayscale crack masks."""
import torch
from torch import nn


def block(cin, cout):
    return nn.Sequential(nn.Conv2d(cin, cout, 3, padding=1), nn.ReLU(),
                         nn.Conv2d(cout, cout, 3, padding=1), nn.ReLU())


class TinyUNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.enc1 = block(1, 8)
        self.enc2 = block(8, 16)
        self.center = block(16, 24)
        self.pool = nn.MaxPool2d(2)
        self.up = nn.Upsample(scale_factor=2, mode="nearest")
        self.dec2 = block(40, 16)
        self.dec1 = block(24, 8)
        self.final = nn.Conv2d(8, 1, 1)

    def forward(self, image):
        first = self.enc1(image)
        second = self.enc2(self.pool(first))
        center = self.center(self.pool(second))
        decoded = self.dec2(torch.cat([self.up(center), second], dim=1))
        return self.final(self.dec1(torch.cat([self.up(decoded), first], dim=1)))


class ExportModel(nn.Module):
    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, image):
        return torch.sigmoid(self.model(image))

