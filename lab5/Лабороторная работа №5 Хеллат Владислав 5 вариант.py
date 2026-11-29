import re
import csv

#1
with open('task1-ru.txt', 'r') as f:
    text = f.read()
pattern = r"(?:[1-9][0-9]*|(?:0|[1-9][0-9]*),[0-9]+|\b\w{6}\b|\b\w{8}\b)"
res = re.findall(pattern, text)
#print(res)


#2
with open('task2.html', 'r') as f:
    text = f.read()
pattern = r'(?<=content=")[^"]+'
res = re.findall(pattern, text)
#print(res)


#3
with open('task3.txt', 'r') as f:
    text = f.read()
pattern_id = r'(?<=\s)\d+(?=\s)'
id = re.findall(pattern_id, text)

pattern_surname = r'\b[A-Z][a-z]+\b'
surname=re.findall(pattern_surname, text)

pattern_email = r'\b\S+@\S+\.\S+\b'
email=re.findall(pattern_email, text)

pattern_date = r'\b\d{4}-\d\d-\d\d\b'
date=re.findall(pattern_date, text)

pattern_site = r'http\S+\b'
site=re.findall(pattern_site, text)

data = [[id[i], surname[i], email[i], date[i], site[i]] for i in range(len(id))]
with open('data.csv', 'w') as f:
    writer=csv.writer(f)
    writer.writerows(data)

#4
with open('task_add.txt', 'r') as f:
    text = f.read()
s = r'[-/\.\s]'
d = r'(?:3[01]|[0-3][0-9])'
m = r'(?:1[0-2]|0[0-9])'
y = r'(?:20\d\d|1\d\d\d)'
pattern_date = f'(?:{d}{s}{m}{s}{y})|{m}{s}{d}{s}{y}|{d}{s}{y}{s}{m}|{m}{s}{y}{s}{d}|{y}{s}{m}{s}{d}|{y}{s}{d}{s}{m}'
date = re.findall(pattern_date, text)
print(date)

pattern1=r'(?<=[\W])\w+\.[a-zA-Z]+(?=[\W])'
res=re.findall(pattern1, text)
# for i in res:
#     print(i)
#print(len(res))
print(res)

pattern_num=r'(?<=[^0-9a-zA-Z])\+{,1}\d{,3}.(?=[^0-9a-zA-Z])'
p1=r'(?<=[\W])\+\d(?:[\W_]{,1}\d){10,14}(?=[\W])'
res1=re.findall(p1, text)
print(res1)
