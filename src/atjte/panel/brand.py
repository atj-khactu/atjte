"""The Strategy Panel's browser-tab icon: the ATJ Research "A" mark, 32x32
PNG (the same image as the ACP control panel's favicon), inline so the page
needs no file and makes no extra request — it rides in the page itself as a
data URI (:mod:`atjte.panel.web`).
"""

FAVICON_PNG_32_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAAAXNSR0IArs4c6QAAAARnQU1B"
    "AACxjwv8YQUAAAAJcEhZcwAADsMAAA7DAcdvqGQAAAMKSURBVFhHxZc/SCNBFMajKCT+iSSI"
    "qCDZgIVYmRQ5/xx4Ykg8EKwUsbAS63OvsFIbT1ELTxBstPC0EtvTwspWLQSxM8LFytPCRhFF"
    "3/HmzN7MfNm5jcLdBz9IvvnmzUuyM7vx+Xw++s+A8a8Bw0h3d5IC/gD4bwAMI6urqzQxMQH+"
    "GwDDyOLiV3p8fKTa2loYeyVgGJmZmSHW1tYWjL0SMIzMzs6KBli9vb0w/grAMCI3kM1mqby8"
    "HDIFAoYRuQHW0tISZAoEDCN6A6xE4h3kCgAMI/kaOD4+puLiYsh6BAwj+RpgjY+PQ9YjYBhx"
    "a+D+/p4aGxsh7wEwXAmFwzQ9/YVubm709YX29vZgjgfAcOXbxgZNTk7SyMiIvraj4eFhmPcX"
    "wMhLPB4XC3AD/P7k5ERfW+j6+pqqq6thvgEwgKKiIjo6OhILTE1NCa+trU1f29Hm5ibUMAAG"
    "YNufneK5Bpjl5WVlYVmpVBrquACGgmVF6e7uziksN1BRUUEXFxfKwjllMhkKBDw9N4ChsLu7"
    "qxTmu6E83tfXp4zLmp9fgHp5AMNhaGhIr0kDAwOQ297e1mNCz8/PFIvFIK8BhiAcDtPPqyul"
    "IH8beo6pq6tzPRsODw8hrwGGYH19XSnE14FlWZDLMTo6quRlfRobg7wEGJRMJvUaZNs25HT2"
    "9/f1aUK3t7cUiUQg/4Jq+P1+Ojs7UwrwGcBngZ7VaWpqooeHB2VuTt93diD/gmrMzc0pE/lC"
    "4lNQz7nBJ6WbBgcHIa800NLSQk9PT8qkhQVPW8mhpKSETk9PlRo5XV5eUigU0uf8eXNwcKBM"
    "yJyfez1MFDo63it1ZK2tren53y/GbFvPUiqV0sOeWVlZ0cs56urqkrM+am5uhq+et6FetBAq"
    "K4P0I5tVaubEP4V0x/RRTU0Ntbe3U2trqyAWi4vfUi9aKA0NDaJuIpGgzs4PlE6nqafnI/X3"
    "9//5Z8Xbq76+XpkYDAapqqpKvObxaDTqPP+XlZVRxLKotLTUGZevE87xnpe3LX/AfB+IH2R/"
    "AXslk22btGOvAAAAAElFTkSuQmCC"
)

#: the app's name: the page's title and the server's first line
APP_NAME = "Strategy Panel"

FAVICON_DATA_URI = "data:image/png;base64," + FAVICON_PNG_32_B64
